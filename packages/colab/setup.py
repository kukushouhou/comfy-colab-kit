# comfy-colab-kit — runs INSIDE the Colab kernel (started by comfy-gate via `colab exec`).
# Input:  KIT_PLAN=/content/kit/plan.json (built by gate/plan.py), optional CF_TUNNEL_TOKEN / HF_TOKEN in env.
# Output protocol on stdout (parsed by gate/session.py):
#   KIT_STAGE <name> start|done <secs>|fail      KIT_PROGRESS <key> <json>
#   KIT_READY <json timings>                     KIT_FAILED stage=<name> error=<repr>
# Ported and generalised from the original moss-colab-kit setup script.
import json
import os
import re
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor

_PLAN_PATH = os.environ.get("KIT_PLAN", "/content/kit/plan.json")
PLAN = json.load(open(_PLAN_PATH)) if os.path.exists(_PLAN_PATH) else {}
COMFY = "/content/ComfyUI"
LOG = "/content/kit_logs"
PORT = 8188
T0 = time.time()
TIMES = {}


def ts(label):
    """Absolute timestamp marker (KIT_TS <epoch> <label>). The gate forwards it as a plain log line."""
    print(f"KIT_TS {time.time():.1f} {label}", flush=True)


ts("import")
HB_FILE = "/content/kit_heartbeat"


class KitAbort(Exception):
    """A stage failed and KIT_FAILED was already printed."""


def fail(msg, stage="tunnel"):
    print(f"KIT_FAILED stage={stage} error={str(msg)!r}"[:800], flush=True)
    raise KitAbort(stage)


class Stage:
    def __init__(self, name):
        self.name = name

    def __enter__(self):
        self.t = time.time()
        print(f"KIT_STAGE {self.name} start", flush=True)
        return self

    def __exit__(self, et, ev, tb):
        d = time.time() - self.t
        TIMES[self.name] = round(d, 1)
        if et:
            print(f"KIT_STAGE {self.name} fail {d:.1f}", flush=True)
            print(f"KIT_FAILED stage={self.name} error={ev!r}"[:800], flush=True)
            # not sys.exit(): inside the Jupyter kernel that dumps a huge (and broken) IPython traceback
            raise KitAbort(self.name) from None
        print(f"KIT_STAGE {self.name} done {d:.1f}", flush=True)


def sh(cmd, check=True, quiet=False, env=None):
    if not quiet:
        print(f"$ {cmd}", flush=True)
    # subprocess output written straight to fd 1 bypasses the Jupyter kernel and never reaches `colab exec`;
    # pipe it through Python's print so the gate (and the wake page log) sees it
    p = subprocess.Popen(["bash", "-lc", cmd], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         text=True, errors="replace")
    for line in p.stdout:
        print(line.rstrip("\n"), flush=True)
    rc = p.wait()
    if check and rc:
        raise RuntimeError(f"failed ({rc}): {cmd}")
    return rc


def up(path="/system_stats"):
    try:
        urllib.request.urlopen(f"http://127.0.0.1:{PORT}{path}", timeout=3)
        return True
    except Exception:
        return False


class _TopLevelSafeRedirect(urllib.request.HTTPRedirectHandler):
    """Strip Authorization when Hugging Face redirects onto a third-party CDN host."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        nr = urllib.request.HTTPRedirectHandler.redirect_request(self, req, fp, code, msg, headers, newurl)
        if nr is not None and urllib.parse.urlparse(newurl).hostname != urllib.parse.urlparse(req.full_url).hostname:
            nr.headers.pop("Authorization", None)
            nr.unredirected_hdrs.pop("Authorization", None)
        return nr


def fetch(url, timeout=60):
    req = urllib.request.Request(url, headers={"User-Agent": "comfy-colab-kit"})
    if os.environ.get("HF_TOKEN") and url.startswith("https://huggingface.co/"):
        req.add_header("Authorization", "Bearer " + os.environ["HF_TOKEN"])
    opener = urllib.request.build_opener(_TopLevelSafeRedirect)
    with opener.open(req, timeout=timeout) as r:
        return r.read()


HF_RE = re.compile(r"^https://huggingface\.co/([^/]+/[^/]+)/resolve/([^/]+)/(.+)$")


# ─────────────────────────── downloads ───────────────────────────
# HF files download in a child process each, so a stalled file can be killed/restarted and background (non-core)
# files can be paused (SIGSTOP) while ComfyUI is executing a prompt.
#
# The downloader is a hand-rolled multi-connection Range fetcher (stdlib only). Rationale, measured on the
# Colab L4 VM: huggingface_hub's classic path tops out around 130-145 MB/s per file, a plain GET reaches
# ~226 MB/s, and 8 parallel Range connections on the same object reach ~700 MB/s (the VM egress ceiling).
# `HF_HUB_ENABLE_HF_TRANSFER` is ignored by huggingface_hub >= 0.32 and Xet stays disabled on purpose
# (Xet-backed repos report 403/429 stalls on shared Colab IPs), so the Range fan-out is the fast path.
# Chunks land in <tmp>/<name>.parts/ so a killed file resumes where it stopped instead of restarting.
DL_SCRIPT = r"""
import os, sys, time, math, shutil, hashlib, threading, queue, subprocess, re
import urllib.request, urllib.error, urllib.parse

REPO, FNAME, REV, TMP = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4]
EXPECT_SHA = (sys.argv[5] if len(sys.argv) > 5 else "")
CONNS = max(1, int(os.environ.get("KIT_DL_CONNS", "8")))
CHUNK = max(16, int(os.environ.get("KIT_DL_CHUNK_MB", "64"))) * 1024 * 1024
TOKEN = os.environ.get("HF_TOKEN") or ""
USE_TOKEN = bool(TOKEN)
URL = "https://huggingface.co/{}/resolve/{}/{}".format(REPO, REV or "main", FNAME)


class Fatal(Exception):
    pass


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    # Follow the HF -> CDN redirect, but never carry the HF token to the CDN host.
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlparse(newurl).netloc != urllib.parse.urlparse(req.full_url).netloc:
            new.headers = {k: v for k, v in new.headers.items() if k.lower() != "authorization"}
        return new


def _probe_size_once(url, with_token):
    opener = urllib.request.build_opener(_SafeRedirect)
    hdrs = {"User-Agent": "comfy-colab-kit", "Range": "bytes=0-0", "Accept-Encoding": "identity"}
    if with_token and TOKEN:
        hdrs["Authorization"] = "Bearer " + TOKEN
    with opener.open(urllib.request.Request(url, headers=hdrs), timeout=45) as r:
        cr = r.headers.get("Content-Range")
        etag = (r.headers.get("ETag") or r.headers.get("x-linked-etag") or "").strip().strip('"')
        if r.status != 206 or not cr:
            raise RuntimeError("server ignored Range (status {})".format(r.status))
        return int(cr.rsplit("/", 1)[1]), etag


def _http_code_from_err(err):
    resp = getattr(err, "response", None)
    sc = getattr(resp, "status_code", None) or getattr(err, "code", None)
    if isinstance(sc, int) and sc in (401, 403):
        return sc
    if "GatedRepoError" in type(err).__name__:
        return 403
    m = re.search(
        r"\b(?:HTTP(?:/\d(?:\.\d)?)?(?:\s+Error)?|status)\s*[:=]?\s*(401|403)\b"
        r"|\b(401)\s+Unauthorized\b|\b(403)\s+(?:Client Error|Forbidden)\b",
        str(err),
        re.IGNORECASE,
    )
    if m:
        return int(m.group(1) or m.group(2) or m.group(3))
    return 0


def total_size(url):
    # One probe request to learn the object size.
    # Tradeoff: If a configured HF_TOKEN is expired/invalid, HF can reject it with 401 or 403 even on
    # public repos, and shared Colab egress IPs can hit transient CDN/rate-limit 403s. Always try one
    # anonymous probe on 401/403 for non-gated repos when a token was sent, and only treat 403 as
    # non-retryable `Fatal` when the model is declared `gated` (public-repo 403 falls through to retry).
    global USE_TOKEN
    is_gated = len(sys.argv) > 6 and sys.argv[6] == "1"
    try:
        return _probe_size_once(url, USE_TOKEN)
    except urllib.error.HTTPError as e:
        if e.code in (401, 403) and is_gated:
            why = ("invalid HF_TOKEN or license not accepted" if TOKEN
                   else "gated repository requires HF_TOKEN_FILE and accepting license")
            raise Fatal("Fatal: HTTP {} on {}/{}: {} on https://huggingface.co/{}".format(
                e.code, REPO, FNAME, why, REPO))
        if e.code in (401, 403) and USE_TOKEN:
            USE_TOKEN = False
            try:
                res = _probe_size_once(url, False)
                print("  HF_TOKEN rejected with {} on public repo {}; continuing anonymously".format(e.code, REPO), flush=True)
                return res
            except urllib.error.HTTPError as anon_err:
                if anon_err.code == 401:
                    raise Fatal("Fatal: HTTP 401 on {}/{}: invalid HF_TOKEN or license not accepted on https://huggingface.co/{}".format(
                        REPO, FNAME, REPO))
                raise
        if e.code == 401:
            why = ("invalid HF_TOKEN or license not accepted" if TOKEN
                   else "gated repository requires HF_TOKEN_FILE and accepting license")
            raise Fatal("Fatal: HTTP 401 on {}/{}: {} on https://huggingface.co/{}".format(
                REPO, FNAME, why, REPO))
        raise


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for blk in iter(lambda: f.read(8 << 20), b""):
            h.update(blk)
    return h.hexdigest()


def fetch_range(url, total, out_path):
    # One disk write pass: chunks are written straight into the final file at their offsets.
    # A sidecar bitmap keeps resume state, so a killed download continues instead of restarting.
    shutil.rmtree(os.path.join(os.path.dirname(out_path) or ".", ".cache"), ignore_errors=True)
    nchunks = max(1, int(math.ceil(total / float(CHUNK))))
    bounds = [(i * CHUNK, min(total, (i + 1) * CHUNK) - 1) for i in range(nchunks)]
    bitmap = out_path + ".chunks"
    done = set()
    if os.path.exists(bitmap):
        if os.path.exists(out_path) and os.path.getsize(out_path) == total:
            with open(bitmap) as f:
                for line in f:
                    line = line.strip()
                    if line.isdigit() and int(line) < nchunks:
                        done.add(int(line))
        else:
            try:
                os.remove(bitmap)
            except OSError:
                pass
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    open_flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0)
    fd = os.open(out_path, open_flags, 0o644)
    os.ftruncate(fd, total)
    state = {"done": sum(bounds[i][1] - bounds[i][0] + 1 for i in done), "inflight": 0}
    lock = threading.Lock()
    io_lock = threading.Lock()

    def _pwrite_all(data, offset):
        if hasattr(os, "pwrite"):
            view = memoryview(data)
            written = 0
            while written < len(view):
                n = os.pwrite(fd, view[written:], offset + written)
                if n <= 0:
                    raise OSError("short pwrite")
                written += n
        else:
            with io_lock:
                os.lseek(fd, offset, os.SEEK_SET)
                view = memoryview(data)
                written = 0
                while written < len(view):
                    n = os.write(fd, view[written:])
                    if n <= 0:
                        raise OSError("short write")
                    written += n

    q = queue.Queue()
    for i, b in enumerate(bounds):
        if i not in done:
            q.put((i, b))
    errors = []

    def worker():
        while True:
            try:
                i, (start_b, end_b) = q.get_nowait()
            except queue.Empty:
                return
            need = end_b - start_b + 1
            have = 0
            attempt = 0
            while have < need and attempt < 6:
                attempt += 1
                try:
                    s = start_b + have
                    hdrs = {"User-Agent": "comfy-colab-kit", "Accept-Encoding": "identity",
                            "Range": "bytes={}-{}".format(s, end_b)}
                    if USE_TOKEN and TOKEN:
                        hdrs["Authorization"] = "Bearer " + TOKEN
                    opener = urllib.request.build_opener(_SafeRedirect)
                    with opener.open(urllib.request.Request(url, headers=hdrs), timeout=45) as r:
                        if r.status != 206:
                            raise RuntimeError("no range support (status {})".format(r.status))
                        buf = b""
                        while True:
                            b = r.read(1 << 20)
                            if not b:
                                break
                            buf += b
                            if len(buf) >= (2 << 20):
                                if have + len(buf) > need:
                                    raise RuntimeError("chunk {} overflow ({} > {})".format(i, have + len(buf), need))
                                _pwrite_all(buf, start_b + have)
                                have += len(buf)
                                with lock:
                                    state["inflight"] += len(buf)
                                buf = b""
                        if buf:
                            if have + len(buf) > need:
                                raise RuntimeError("chunk {} overflow ({} > {})".format(i, have + len(buf), need))
                            _pwrite_all(buf, start_b + have)
                            have += len(buf)
                            with lock:
                                state["inflight"] += len(buf)
                except Exception as e:
                    if attempt >= 6:
                        with lock:
                            errors.append("chunk {}: {!r}".format(i, e))
                        break
                    time.sleep(min(20, 2 * attempt))
            if have == need:
                with lock:
                    state["inflight"] -= need
                    state["done"] += need
                    with open(bitmap, "a") as f:
                        f.write("{}\n".format(i))
            else:
                with lock:
                    state["inflight"] -= have
                    if not any(err.startswith("chunk {}:".format(i)) for err in errors):
                        errors.append("chunk {}: incomplete ({}/{})".format(i, have, need))

    stop_mon = threading.Event()
    threads = [threading.Thread(target=worker, daemon=True) for _ in range(min(CONNS, max(1, nchunks)))]
    for t in threads:
        t.start()

    def report():
        while not stop_mon.wait(1.0) and any(t.is_alive() for t in threads):
            with lock:
                n = state["done"] + state["inflight"]
            print("DL_PROGRESS {} {}".format(n, total), flush=True)
    mon = threading.Thread(target=report, daemon=True)
    mon.start()
    try:
        for t in threads:
            t.join()
        stop_mon.set()
        mon.join(2)
    finally:
        os.close(fd)
    if errors:
        raise RuntimeError("; ".join(errors[:3]))
    if os.path.getsize(out_path) != total:
        raise RuntimeError("size mismatch")
    print("DL_PROGRESS {} {}".format(total, total), flush=True)


def _dir_actual_bytes(root_dir):
    total_b = 0
    for r_dir, _, f_list in os.walk(root_dir):
        for fn in f_list:
            if fn.endswith((".chunks", ".lock", ".metadata")):
                continue
            try:
                st_info = os.lstat(os.path.join(r_dir, fn))
                blocks = getattr(st_info, "st_blocks", None)
                total_b += (blocks * 512) if blocks is not None else st_info.st_size
            except OSError:
                pass
    return total_b


out = None
total = 0
try:
    total, etag = total_size(URL)
    out = os.path.join(TMP, os.path.basename(FNAME))
    fetch_range(URL, total, out)
    if EXPECT_SHA and os.environ.get("KIT_VERIFY_SHA") == "1":
        if sha256_of(out).lower() != EXPECT_SHA.lower():
            os.remove(out)
            if os.path.exists(out + ".chunks"):
                os.remove(out + ".chunks")
            raise Fatal("Fatal: sha256 mismatch")  # corrupt transfer: retrying the same way will not help
except Fatal as fe:
    sys.stderr.write(str(fe) + "\n")
    sys.exit(2)
except Exception as e:
    # Remove any pre-allocated sparse Range target and old fallback cache before fallback so
    # /content/hf never holds double copies (~70 GB ENOSPC on BF16 models).
    if out:
        for stale_p in (out, out + ".chunks"):
            try:
                if os.path.exists(stale_p):
                    os.remove(stale_p)
            except OSError:
                pass
    shutil.rmtree(os.path.join(TMP, ".cache"), ignore_errors=True)
    print("  range download failed ({!r}); falling back to huggingface_hub".format(e), flush=True)
    os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "1"
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    is_gated = len(sys.argv) > 6 and sys.argv[6] == "1"
    baseline_b = _dir_actual_bytes(TMP)
    fb_stop = threading.Event()
    fb_boot_deadline = time.time() + 180.0

    def _report_fallback():
        while not fb_stop.wait(1.0):
            cur_b = _dir_actual_bytes(TMP)
            if cur_b > baseline_b:
                print("DL_PROGRESS {} {}".format(cur_b, total or cur_b), flush=True)
            elif time.time() < fb_boot_deadline:
                # Keep stall watchdog informed during bounded pip bootstrap / pre-first-byte redirect handshake.
                print("DL_ALIVE", flush=True)

    fb_mon = threading.Thread(target=_report_fallback, daemon=True)
    fb_mon.start()
    try:
        try:
            from huggingface_hub import hf_hub_download
        except ImportError:
            subprocess.run([sys.executable, "-m", "pip", "install", "-q", "huggingface_hub"], check=False, timeout=180)
            from huggingface_hub import hf_hub_download
        eff_tok = TOKEN if (USE_TOKEN and TOKEN) else False
        try:
            out = hf_hub_download(REPO, FNAME, revision=REV or "main", local_dir=TMP, token=eff_tok)
        except Exception as hf_err:
            code = _http_code_from_err(hf_err)
            if is_gated and code in (401, 403):
                why = ("invalid HF_TOKEN or license not accepted" if TOKEN
                       else "gated repository requires HF_TOKEN_FILE and accepting license")
                sys.stderr.write("Fatal: HTTP {} on {}/{}: {} on https://huggingface.co/{}\n".format(
                    code, REPO, FNAME, why, REPO))
                sys.exit(2)
            elif eff_tok and not is_gated and code in (401, 403):
                try:
                    out = hf_hub_download(REPO, FNAME, revision=REV or "main", local_dir=TMP, token=False)
                except Exception as anon_hf_err:
                    anon_code = _http_code_from_err(anon_hf_err)
                    if anon_code == 401:
                        sys.stderr.write("Fatal: HTTP 401 on {}/{}: invalid HF_TOKEN or license not accepted on https://huggingface.co/{}\n".format(
                            REPO, FNAME, REPO))
                        sys.exit(2)
                    raise
            elif code == 401:
                why = ("invalid HF_TOKEN or license not accepted" if TOKEN
                       else "gated repository requires HF_TOKEN_FILE and accepting license")
                sys.stderr.write("Fatal: HTTP 401 on {}/{}: {} on https://huggingface.co/{}\n".format(
                    REPO, FNAME, why, REPO))
                sys.exit(2)
            else:
                raise
    finally:
        fb_stop.set()
        fb_mon.join(2)
print(out, flush=True)
"""
HF_DL_SCRIPT = DL_SCRIPT
DISK_HF_TMP = "/content/hf"
HF_TMP = DISK_HF_TMP
RAM_STORE_DIR = "/mnt/ram"
STORE_ROOT = None   # set to a RAM tmpfs root when the RAM model store is active
MIN_RUNTIME_RAM_FLOOR_BYTES = 12 * 1000 ** 3
RUNTIME_DECODE_HEADROOM_BYTES = 20 * 1000 ** 3
STALL_S = int(os.environ.get("KIT_STALL_S", "60"))
RETRYABLE = re.compile(
    r"429|Too Many|(?:HTTP(?:/\d(?:\.\d)?)?(?:\s+Error)?|status)\s*[:=]?\s*(?:403|5\d\d)|\b403\s+Client Error|\bForbidden for url|\b50[0-5]\b|"
    r"IncompleteRead|SSLError|EOF occurred|timed out|Timeout|Connection|reset by peer",
    re.IGNORECASE,
)


def mem_available():
    """Bytes of RAM the kernel can hand out right now."""
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    return 0


def runtime_ram_reserve_bytes(total_model_bytes):
    """RAM that must remain free AFTER tmpfs weights are stored: 1x model footprint for CPU
    offloading (minimum 12 GB) plus 20 GB for Python/CUDA host memory and video decode buffers."""
    return max(int(total_model_bytes), MIN_RUNTIME_RAM_FLOOR_BYTES) + RUNTIME_DECODE_HEADROOM_BYTES


def _purge_hf_staging_dir(hf_dir, keep_entries=None):
    if not os.path.isdir(hf_dir):
        return
    keep = set(keep_entries or ())
    try:
        entries = os.listdir(hf_dir)
    except OSError:
        return
    for entry in entries:
        if entry.startswith("node_") or entry in keep:
            continue
        epath = os.path.join(hf_dir, entry)
        try:
            if os.path.isdir(epath) and not os.path.islink(epath):
                shutil.rmtree(epath, ignore_errors=True)
            else:
                os.unlink(epath)
        except OSError:
            pass


def evacuate_ram_models_to_disk(root=None):
    """Move any weights still sitting in /mnt/ram/models back to COMFY/models on disk (and purge
    stranded /mnt/ram/hf staging shards) so tmpfs RAM is reclaimed when falling back to disk mode."""
    root = root or RAM_STORE_DIR
    _purge_hf_staging_dir(f"{root}/hf")
    ram_models = f"{root}/models"
    if not os.path.isdir(ram_models) or not os.path.isdir(COMFY):
        return 0
    if os.path.islink(f"{COMFY}/models") or _path_is_under(os.path.realpath(f"{COMFY}/models"), root):
        return 0
    reclaimed = 0
    for dirpath, _, filenames in os.walk(ram_models):
        for fname in filenames:
            src_file = os.path.join(dirpath, fname)
            if os.path.islink(src_file) or not os.path.isfile(src_file):
                continue
            rel = os.path.relpath(src_file, ram_models).replace("\\", "/")
            dst_file = f"{COMFY}/models/{rel}"
            tmp_dst = dst_file + ".evac"
            try:
                sz = os.path.getsize(src_file)
                dst_dir = os.path.dirname(dst_file)
                os.makedirs(dst_dir, exist_ok=True)
                if _path_is_under(os.path.realpath(dst_dir), root):
                    continue
                if os.path.exists(dst_file) and not os.path.islink(dst_file) and os.path.samefile(src_file, dst_file):
                    continue
                # If disk already holds a separate real file (not the same inode as src_file), drop the RAM copy
                if (
                    os.path.isfile(dst_file)
                    and not os.path.islink(dst_file)
                    and os.path.getsize(dst_file) == sz
                ):
                    os.unlink(src_file)
                    reclaimed += sz
                    continue
                disk_free = shutil.disk_usage(dst_dir).free
                if disk_free <= sz + (2 * 1000 ** 3):
                    continue
                shutil.copyfile(src_file, tmp_dst)
                if os.path.getsize(tmp_dst) != sz:
                    raise OSError("short evacuated copy")
                os.replace(tmp_dst, dst_file)
                os.unlink(src_file)
                reclaimed += sz
            except OSError:
                try:
                    if os.path.lexists(tmp_dst):
                        os.unlink(tmp_dst)
                except OSError:
                    pass
    if reclaimed > 0:
        print(f"  model store: evacuated {reclaimed / 1e9:.2f} GB from {root} to disk to free system RAM", flush=True)
    return reclaimed


def _path_is_under(path, root):
    if not path or not root:
        return False
    rp = os.path.normcase(os.path.realpath(root)).replace("\\", "/").rstrip("/") + "/"
    pp = os.path.normcase(os.path.realpath(path)).replace("\\", "/")
    return pp.startswith(rp)


def _reset_store_globals_to_disk():
    global HF_TMP, STORE_ROOT
    STORE_ROOT = None
    HF_TMP = DISK_HF_TMP


def setup_model_store(plan):
    """Optionally keep the model files in a RAM-backed tmpfs instead of on the VM disk.

    Default is "disk". When "ram" is explicitly requested, only admit the profile into tmpfs if
    free RAM covers both the tmpfs storage delta (1.15x) AND full runtime execution headroom
    (>= 1x total model footprint for CPU weight offloading + 20 GB for high-res video decoding).
    """
    raw_mode = None
    if isinstance(plan, dict) and plan.get("model_store"):
        raw_mode = plan.get("model_store")
    if raw_mode is None or not str(raw_mode).strip():
        raw_mode = os.environ.get("KIT_MODEL_STORE")
    if raw_mode is None or not str(raw_mode).strip():
        raw_mode = PLAN.get("model_store", "disk")
    mode = str(raw_mode or "disk").strip().lower()
    is_fetch = bool(isinstance(plan, dict) and plan.get("fetch_only"))
    root = RAM_STORE_DIR
    if mode != "ram":
        _reset_store_globals_to_disk()
        if not is_fetch:
            evacuate_ram_models_to_disk(root)
        return None
    models = (plan.get("models") if isinstance(plan, dict) else None) or []
    total = sum(int((m.get("size_gb") or 0) * 1e9) for m in models)
    needed_delta = sum(
        int((m.get("size_gb") or 0) * 1e9)
        for m in models
        if not os.path.exists(f"{root}/models/{m['dest']}")
    )
    avail = mem_available()
    reserve = runtime_ram_reserve_bytes(total)
    need = int(needed_delta * 1.15) + reserve
    if avail < need:
        print(
            f"  model store: RAM {avail / 1e9:.1f} GB free < {need / 1e9:.1f} GB needed "
            f"({needed_delta / 1e9:.1f} GB new tmpfs + {reserve / 1e9:.1f} GB runtime reserve) -> disk",
            flush=True,
        )
        _reset_store_globals_to_disk()
        if not is_fetch:
            evacuate_ram_models_to_disk(root)
        return None
    os.makedirs(root, exist_ok=True)
    size_mb = int((total * 1.15 + 2 * 1000 ** 3) // (1024 * 1024))
    mounts_txt = open("/proc/mounts").read() if os.path.exists("/proc/mounts") else ""
    if root not in mounts_txt:
        rc = sh(f"mount -t tmpfs -o size={size_mb}M,mode=0755 tmpfs {root}", check=False, quiet=True)
        if rc:
            print("  model store: tmpfs mount failed -> disk", flush=True)
            _reset_store_globals_to_disk()
            return None
    else:
        # Colab containers disallow `mount -o remount` on an already-mounted tmpfs.
        # Reuse /mnt/ram only if it is actually writable and has enough free space for this profile.
        try:
            ram_free = shutil.disk_usage(root).free
        except OSError:
            ram_free = 0
        min_free = int(needed_delta * 1.15) + (1 * 1000 ** 3)
        if ram_free < min_free:
            print(f"  model store: existing {root} free {ram_free / 1e9:.1f} GB < {min_free / 1e9:.1f} GB needed -> disk", flush=True)
            _reset_store_globals_to_disk()
            if not is_fetch:
                evacuate_ram_models_to_disk(root)
            return None
        try:
            probe = f"{root}/.kit_rw_probe"
            with open(probe, "wb") as f:
                f.write(b"1")
            os.unlink(probe)
        except OSError:
            print(f"  model store: existing {root} is not writable -> disk", flush=True)
            _reset_store_globals_to_disk()
            if not is_fetch:
                evacuate_ram_models_to_disk(root)
            return None
    os.makedirs(f"{root}/models", exist_ok=True)
    actual_gb = shutil.disk_usage(root).total / (1024 ** 3)
    print(f"  model store: RAM tmpfs at {root} ({total / 1e9:.1f} GB models, {actual_gb:.0f} GB tmpfs)", flush=True)
    return root


def point_models_to(root):
    """Stage downloads on the RAM filesystem. Model files are placed in the RAM store and exposed to
    ComfyUI as symlinks, so an on-demand workflow that no longer fits in RAM simply lands on disk
    instead of failing with ENOSPC."""
    global HF_TMP, STORE_ROOT
    os.makedirs(f"{root}/models", exist_ok=True)
    HF_TMP = f"{root}/hf"  # same filesystem -> the final move is a rename, not a copy
    STORE_ROOT = root
    os.makedirs(HF_TMP, exist_ok=True)


def du(path):
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            if f.endswith((".chunks", ".lock", ".metadata")):
                continue
            try:
                st_info = os.lstat(os.path.join(root, f))
                blocks = getattr(st_info, "st_blocks", None)
                total += (blocks * 512) if blocks is not None else st_info.st_size
            except OSError:
                pass
    return total


def _kill_proc_tree(p):
    if os.name != "nt" and hasattr(os, "killpg"):
        try:
            os.killpg(p.pid, signal.SIGKILL)
            return
        except OSError:
            pass
    try:
        p.kill()
    except OSError:
        pass


def comfy_busy():
    """True while ComfyUI is executing a prompt (background downloads pause)."""
    try:
        q = json.loads(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/queue", timeout=3).read())
        return bool(q.get("queue_running"))
    except Exception:
        return False


class Downloads:
    def __init__(self, models, concurrency, busy=comfy_busy, stall_s=STALL_S):
        self.models = models
        self.size = {m["id"]: int((m.get("size_gb") or 0) * 1e9) for m in models}
        self.total = sum(self.size.values())
        self.core_ids = [m["id"] for m in models if m.get("core")]
        self.core_total = sum(self.size[i] for i in self.core_ids)
        self.done_bytes, self.core_done_bytes = 0, 0
        self.files_done = 0
        self.errors = []
        self.restarts = 0
        self.lock = threading.Lock()
        self.live = {}   # id -> tmp dir of an in-flight HF download
        self.child_bytes = {}  # id -> bytes the downloader child reports (accurate with sparse writes)
        self.procs = {}  # id -> (Popen, pausable)
        self.paused = False
        self.pending_links = []  # (target, dst) pairs deferred until COMFY directory exists
        self.busy, self.stall_s = busy, stall_s
        self.pool = ThreadPoolExecutor(max_workers=max(1, concurrency))
        self.bg_pool = ThreadPoolExecutor(max_workers=max(1, concurrency))
        self.core_done = threading.Event()
        self._stopped = threading.Event()
        self.futures = {}
        self.t0 = time.time()

    def start(self):
        # core first, biggest first: the critical path is the largest core file
        order = sorted(self.models, key=lambda m: (not m.get("core"), -(m.get("size_gb") or 0)))
        seen_sha = {}
        for m in order:
            sha = m.get("sha256")
            if sha and sha in seen_sha:
                # identical file under a second name: link after the first one lands
                self.futures[m["id"]] = self.bg_pool.submit(self._link_after, seen_sha[sha], m)
                continue
            if sha:
                seen_sha[sha] = m["id"]
            if m.get("core"):
                self.futures[m["id"]] = self.pool.submit(self._one, m)
            else:
                # non-core files must not steal bandwidth from the critical path: they start once core is done
                self.futures[m["id"]] = self.bg_pool.submit(self._after_core, m)
        core = [self.futures[i] for i in self.core_ids if i in self.futures]
        threading.Thread(target=lambda: ([f.exception() for f in core], self.core_done.set()), daemon=True).start()
        threading.Thread(target=self._report, daemon=True).start()
        threading.Thread(target=self._pauser, daemon=True).start()

    def all_done(self):
        return self._stopped.is_set() or self.files_done >= len(self.models) or bool(self.errors)

    def stop(self):
        self._stopped.set()
        self.core_done.set()
        with self.lock:
            procs = list(self.procs.values())
            self.procs.clear()
        for p, _ in procs:
            if p.poll() is None:
                try:
                    p.kill()
                except OSError:
                    pass
        self.pool.shutdown(wait=False, cancel_futures=True)
        self.bg_pool.shutdown(wait=False, cancel_futures=True)

    def _after_core(self, m):
        self.core_done.wait()
        if self._stopped.is_set():
            return
        while self.paused and not self._stopped.is_set():
            if self._stopped.wait(1):
                return
        if self._stopped.is_set():
            return
        return self._one(m)

    def _link_after(self, first_id, m):
        if self._stopped.is_set():
            return
        self.futures[first_id].result()
        if self._stopped.is_set():
            return
        src = next(x for x in self.models if x["id"] == first_id)
        ram_cand = f"{STORE_ROOT}/models/{src['dest']}" if STORE_ROOT else ""
        src_target = ram_cand if (ram_cand and os.path.exists(ram_cand)) else f"{COMFY}/models/{src['dest']}"
        dst = f"{COMFY}/models/{m['dest']}"
        if not os.path.isdir(COMFY):
            with self.lock:
                self.pending_links.append((src_target, dst))
        else:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.islink(dst) and not os.path.exists(dst):
                os.unlink(dst)
            if not (os.path.islink(dst) or os.path.exists(dst)):
                disk_src = f"{COMFY}/models/{src['dest']}"
                if os.path.exists(src_target):
                    os.symlink(src_target, dst)
                elif os.path.exists(disk_src):
                    os.link(disk_src, dst)
                else:
                    err = f"duplicate-sha source missing for {m['dest']} (expected {src_target})"
                    with self.lock:
                        self.errors.append(f"{m['id']}: {err}")
                    raise RuntimeError(err)
        self._finish(m)

    def _pauser(self):
        while not self.all_done():
            if self._stopped.wait(2):
                return
            want = self.busy()
            if want == self.paused:
                continue
            self.paused = want
            for p, pausable in list(self.procs.values()):
                if pausable and p.poll() is None:
                    try:
                        p.send_signal(signal.SIGSTOP if want else signal.SIGCONT)
                    except OSError:
                        pass
            print(f"  background downloads {'paused: prompt running' if want else 'resumed'}", flush=True)

    def _hf(self, m, repo, rev, fname, dst):
        use_disk_tmp = bool(STORE_ROOT and _path_is_under(HF_TMP, STORE_ROOT) and not _path_is_under(dst, STORE_ROOT))
        tmp = f"{DISK_HF_TMP if use_disk_tmp else HF_TMP}/{m['id']}"
        pausable = not m.get("core")
        attempt = 0
        stall_count = 0
        while not self._stopped.is_set():
            with self.lock:
                # Clear any byte count left over from a previous killed/failed attempt before spawning
                # so progress reporting and stall detection never inherit a frozen byte watermark.
                self.child_bytes.pop(m["id"], None)
            cmd = [sys.executable, "-c", HF_DL_SCRIPT, repo, fname, rev, tmp, m.get("sha256") or ""]
            if m.get("gated"):
                cmd.append("1")
            p = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",
                start_new_session=(os.name != "nt"),
            )
            with self.lock:
                if self._stopped.is_set():
                    _kill_proc_tree(p)
                    p.wait()
                    return
                self.child_bytes.pop(m["id"], None)
                self.live[m["id"]] = tmp
                self.procs[m["id"]] = (p, pausable)
            if pausable and self.paused:
                p.send_signal(signal.SIGSTOP)
            out = []
            alive_box = [0.0]

            def _pump():
                for line in p.stdout:
                    if line.startswith("DL_PROGRESS "):
                        try:
                            n = int(line.split()[1])
                            with self.lock:
                                self.child_bytes[m["id"]] = n
                        except (IndexError, ValueError):
                            pass
                    elif line.startswith("DL_ALIVE"):
                        with self.lock:
                            alive_box[0] = time.time()
                    else:
                        out.append(line)
            reader = threading.Thread(target=_pump, daemon=True)
            reader.start()
            last, last_t, stalled = -1, time.time(), False
            while p.poll() is None:
                if self._stopped.wait(3):
                    _kill_proc_tree(p)
                    break
                if pausable and self.paused:
                    last_t = time.time()  # paused time is not a stall
                    continue
                with self.lock:
                    reported = self.child_bytes.get(m["id"])
                    alive_t = alive_box[0]
                size = reported if reported is not None else du(tmp)
                target = int(m.get("size_gb", 0) * 1e9)
                is_verifying = target > 0 and size >= int(target * 0.98)
                max_stall = (self.stall_s * 3) if is_verifying else self.stall_s
                if size != last:
                    last, last_t = size, time.time()
                elif alive_t > last_t:
                    last_t = alive_t
                elif time.time() - last_t > max_stall:
                    print(f"  stall: no bytes for {max_stall}s on {m['id']}; restarting that file", flush=True)
                    _kill_proc_tree(p)
                    stalled = True
                    break
            p.wait()
            reader.join(5)
            with self.lock:
                self.procs.pop(m["id"], None)
            if self._stopped.is_set():
                return
            text = "".join(out).strip()
            if p.returncode == 0 and not stalled and text:
                path = text.splitlines()[-1].strip()
                break
            attempt += 1
            if stalled:
                self.restarts += 1
                stall_count += 1
            is_fatal = "Fatal:" in text or p.returncode == 2
            if is_fatal or attempt >= 8 or (not stalled and not RETRYABLE.search(text)):
                if stalled and not is_fatal:
                    prog_gb = max(0.0, float(last)) / 1e9
                    tot_gb = float(m.get("size_gb") or 0)
                    tail_note = f" ({text[-160:]})" if text else ""
                    raise RuntimeError(
                        f"download stalled {stall_count} times across {attempt} attempts ({prog_gb:.2f}/{tot_gb:.2f} GB) from {repo}/{fname}{tail_note}"
                    )
                raise RuntimeError(text[-300:] or f"exit {p.returncode}")
            wait = 2 if stalled else min(120, 10 * 2 ** (attempt - 1))
            if not stalled:
                print(f"  retry {m['id']} in {wait}s ({text[-120:]})", flush=True)
            if self._stopped.wait(wait):
                return
        if self._stopped.is_set():
            return
        shutil.move(path, dst)  # local_dir keeps repo subfolders; the file always lands flat at models/<dest>
        with self.lock:
            self.live[m["id"]] = dst
        shutil.rmtree(tmp, ignore_errors=True)

    def _ram_target(self, m):
        """Where this file should really live: the RAM store when both tmpfs space and runtime RAM reserve fit, disk otherwise."""
        if not STORE_ROOT:
            return None
        cand = f"{STORE_ROOT}/models/{m['dest']}"
        if os.path.exists(cand):
            return cand
        try:
            free = shutil.disk_usage(STORE_ROOT).free
        except OSError:
            return None
        need = int((m.get("size_gb") or 0) * 1e9 * 1.15) + 1 * 1000 ** 3
        if free <= need:
            return None
        if mem_available() < need + runtime_ram_reserve_bytes(self.total):
            return None
        return cand

    def _link(self, target, dst):
        if not os.path.isdir(COMFY):
            with self.lock:
                self.pending_links.append((target, dst))
            return
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        if os.path.islink(dst) or os.path.exists(dst):
            os.remove(dst) if os.path.islink(dst) else os.remove(dst)
        os.symlink(target, dst)

    def sync_links(self):
        """Link any downloads that finished before ComfyUI was cloned."""
        with self.lock:
            links = list(self.pending_links)
            self.pending_links.clear()
        for target, dst in links:
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.islink(dst) or os.path.exists(dst):
                os.remove(dst)
            os.symlink(target, dst)

    def _one(self, m):
        if self._stopped.is_set():
            return
        dst = f"{COMFY}/models/{m['dest']}"
        target = self._ram_target(m) or dst
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if os.path.islink(target) and not os.path.exists(target):
            os.unlink(target)
        if os.path.exists(target):
            if target != dst:
                self._link(target, dst)
            return self._finish(m)
        hm = HF_RE.match(m["url"])
        try:
            if hm:
                self._hf(m, hm.group(1), hm.group(2), hm.group(3), target)
            else:
                rc = sh(f"aria2c -q -x16 -s16 -k1M -d '{os.path.dirname(target)}' -o '{os.path.basename(target)}' '{m['url']}'",
                        check=False, quiet=True) if shutil.which("aria2c") else 1
                if rc:
                    with urllib.request.urlopen(m["url"], timeout=60) as r, open(target + ".part", "wb") as f:
                        shutil.copyfileobj(r, f, 8 << 20)
                    os.replace(target + ".part", target)
                if m.get("sha256"):
                    out = subprocess.run(["sha256sum", target], capture_output=True, text=True).stdout.split()[0]
                    if out.lower() != m["sha256"].lower():
                        os.remove(target)
                        raise RuntimeError(f"sha256 mismatch for {m['dest']}")
        except Exception as e:
            with self.lock:
                self.errors.append(f"{m['id']}: {e}")
            print(f"download failed {m['id']}: {e}", flush=True)
            raise
        if target != dst:
            self._link(target, dst)
        self._finish(m)

    def _finish(self, m):
        with self.lock:
            self.live.pop(m["id"], None)
            self.child_bytes.pop(m["id"], None)
            self.files_done += 1
            self.done_bytes += self.size[m["id"]]
            if m.get("core"):
                self.core_done_bytes += self.size[m["id"]]
        print(f"  ok {m['dest']}", flush=True)

    def snapshot(self):
        with self.lock:
            live = dict(self.live)
            done, core_done = self.done_bytes, self.core_done_bytes
        inflight = {}
        for i, t in live.items():
            reported = self.child_bytes.get(i)
            n = reported if reported is not None else du(t)
            inflight[i] = min(n, self.size[i] or 1 << 62)
        cur_b = done + sum(inflight.values())
        cur_cb = core_done + sum(v for i, v in inflight.items() if i in self.core_ids)
        with self.lock:
            if not hasattr(self, "_max_b"):
                self._max_b, self._max_cb = 0, 0
            self._max_b = max(self._max_b, cur_b)
            self._max_cb = max(self._max_cb, cur_cb)
            return (self._max_b, self._max_cb)

    def progress(self, rate, eta=None):
        b, cb = self.snapshot()
        left = max(0, self.total - b)
        if eta is None and rate > 1e5 and not self.paused:
            eta = int(left / rate)
        return {
            "bytes_done": b, "bytes_total": self.total,
            "core_bytes_done": cb, "core_bytes_total": self.core_total,
            "bytes_per_s": int(rate), "eta_s": eta,
            "files_done": self.files_done, "files_total": len(self.models),
            "core_done": self.core_done.is_set(), "paused": self.paused, "restarts": self.restarts,
            # legacy, file-granular
            "done_gb": round(b / 1e9, 2), "total_gb": round(self.total / 1e9, 2),
        }

    def _report(self):
        last_b, last_t, rate = self.snapshot()[0], time.time(), 0.0
        while not self.all_done():
            if self._stopped.wait(5):
                return
            b, now = self.snapshot()[0], time.time()
            inst = max(0.0, (b - last_b) / max(1e-6, now - last_t))
            rate = inst if rate == 0 else 0.6 * rate + 0.4 * inst  # smoothed for a steady ETA
            last_b, last_t = b, now
            avg_rate = b / max(1.0, now - self.t0)
            effective_eta_rate = max(rate, 0.4 * avg_rate)
            left = max(0, self.total - b)
            eta = int(left / effective_eta_rate) if effective_eta_rate > 1e5 and not self.paused else None
            if not self._stopped.is_set():
                print("KIT_PROGRESS download " + json.dumps(self.progress(rate, eta=eta)), flush=True)
        if not self._stopped.is_set():
            print("KIT_PROGRESS download " + json.dumps(self.progress(0, eta=0)), flush=True)

    def wait(self, ids):
        for i in ids:
            self.futures[i].result()
        if set(self.core_ids).issubset(set(ids)):
            self.core_done.wait()


# ─────────────────────────── workflows ───────────────────────────
def png_workflow(data):
    b, i = data[8:], 0
    while i < len(b):
        n, = struct.unpack(">I", b[i:i + 4])
        t, d = b[i + 4:i + 8], b[i + 8:i + 8 + n]
        i += 12 + n
        if t == b"tEXt" and d.startswith(b"workflow\0"):
            return json.loads(d.split(b"\0", 1)[1])
    raise RuntimeError("PNG has no embedded workflow")


def remap_models(obj, aliases):
    """Profile `model_aliases`: rewrite loader filenames anywhere in a UI graph (nodes, subgraph definitions) or an
    API prompt (inputs), so every workflow uses the profile's shared weights. Returns the number of rewrites."""
    if not aliases:
        return 0
    n = 0
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and v in aliases:
                obj[k] = aliases[v]
                n += 1
            else:
                n += remap_models(v, aliases)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            if isinstance(v, str) and v in aliases:
                obj[i] = aliases[v]
                n += 1
            else:
                n += remap_models(v, aliases)
    return n


def _slot_type_for(wname, node=None):
    if wname in ("text", "prompt", "replace"):
        return "STRING"
    if wname in ("enhance", "original_size"):
        return "BOOLEAN"
    if wname in ("seconds", "context_length") and node and node.get("type") == "KitH3Continue":
        return "INT"
    if wname in ("seed", "noise_seed", "width", "height", "batch_size", "length", "steps"):
        return "INT"
    if wname == "image":
        if isinstance(node, dict) and str(node.get("type") or "") in ("LoadImage", "LoadImageMask", "LoadImageOutput"):
            return "COMBO"
        return "IMAGE"
    if wname in ("switch", "switch_1"):
        return "BOOLEAN"
    if wname in ("denoise", "fps", "frame_rate", "cfg", "megapixels", "resize_type.megapixels", "strength"):
        return "FLOAT"
    if wname in ("choice", "aspect_ratio", "file", "vae_name"):
        return "COMBO"
    # Ambiguous generic names (e.g. "value", "value_1") depend on the backing Primitive / Math node
    if isinstance(node, dict):
        ntype = str(node.get("type") or "")
        if ntype == "PrimitiveBoolean":
            return "BOOLEAN"
        if ntype == "PrimitiveInt":
            return "INT"
        if ntype == "PrimitiveFloat":
            return "FLOAT"
        if ntype in ("PrimitiveString", "PrimitiveStringMultiline", "StringMultiline"):
            return "STRING"
        named = node.get("widgets_values_named")
        if isinstance(named, dict) and wname in named:
            nv = named[wname]
            if isinstance(nv, bool):
                return "BOOLEAN"
            if isinstance(nv, float):
                return "FLOAT"
            if isinstance(nv, int):
                return "INT"
            if isinstance(nv, str):
                return "STRING"
        wvals = node.get("widgets_values")
        if isinstance(wvals, list) and len(wvals) == 1:
            wv0 = wvals[0]
            if isinstance(wv0, bool):
                return "BOOLEAN"
            if isinstance(wv0, float):
                return "FLOAT"
            if isinstance(wv0, int):
                return "INT"
            if isinstance(wv0, str):
                return "STRING"
    if wname == "value":
        return "STRING"
    if wname == "value_1":
        return "INT"
    return "*"


def decorate_app_nodes(g, wf):
    """Ensure nodes and widgets exposed in App Mode have clean, descriptive titles and labels."""
    nodes = {n["id"]: n for n in g.get("nodes", [])}
    for item in wf.get("app_inputs", []):
        nid, wname = item[0], item[1]
        custom_label = item[2] if len(item) > 2 and item[2] else None
        node = nodes.get(nid)
        if not node:
            continue
        ntype = str(node.get("type", ""))
        is_subgraph = bool(re.fullmatch(r"[0-9a-f-]{36}", ntype))
        curr_title = str(node.get("title") or "")
        curr_lower = curr_title.lower()

        default_label = None
        new_title = None

        if wname == "image":
            if "1" in curr_lower or "first" in curr_lower:
                default_label = "首张参考底图 (First Image)"
                new_title = "参考底图 (Input Image)"
            elif "2" in curr_lower or "second" in curr_lower or nid in (19, 475):
                default_label = "第二张参考底图 (Second Image)"
                new_title = "参考底图 (Input Image)"
            else:
                default_label = "参考底图 (Input Image)"
                new_title = "参考底图 (Input Image)"
        elif wname == "denoise":
            default_label = "重绘幅度 (Denoise)"
            new_title = "重绘幅度 (Denoise)"
        elif wname == "choice":
            default_label = "画质与速度预设 (Preset)"
            new_title = "画质与速度预设 (Preset)"
        elif wname in ("seed", "noise_seed"):
            default_label = "随机种子 (Seed)"
            new_title = "随机种子 (Seed)"
        elif wname == "width":
            default_label = "图像宽度 (Width)"
            new_title = "图像尺寸 (Image Size)"
        elif wname == "height":
            default_label = "图像高度 (Height)"
            new_title = "图像尺寸 (Image Size)"
        elif wname == "length":
            default_label = "视频帧数 (Frames)"
            new_title = "视频尺寸与时长 (Video Size & Length)"
        elif wname in ("fps", "frame_rate"):
            default_label = "视频帧率 (FPS)"
            new_title = "视频帧率 (FPS)"
        elif wname == "batch_size":
            default_label = "生成张数 (Batch Size)"
            new_title = "图像尺寸 (Image Size)"
        elif wname in ("switch", "switch_1"):
            default_label = "提示词增强 (Prompt Enhancer)"
            new_title = "提示词增强 (Prompt Enhancer)"
        elif wname in ("value", "text", "prompt", "replace"):
            if ntype == "PrimitiveBoolean" or (
                isinstance(node.get("widgets_values"), list)
                and len(node["widgets_values"]) == 1
                and isinstance(node["widgets_values"][0], bool)
            ):
                default_label = "提示词增强 (Prompt Enhancer)"
                new_title = "提示词增强 (Prompt Enhancer)"
            elif "width" in curr_lower:
                default_label = "图像宽度 (Width)"
                new_title = "图像宽度 (Width)"
            elif "height" in curr_lower:
                default_label = "图像高度 (Height)"
                new_title = "图像高度 (Height)"
            elif "batch" in curr_lower:
                default_label = "生成张数 (Batch Size)"
                new_title = "生成张数 (Batch Size)"
            elif "seed" in curr_lower or ntype == "PrimitiveInt":
                default_label = "随机种子 (Seed)"
                new_title = "随机种子 (Seed)"
            elif "neg" in curr_lower or nid in (4, 8, 33, 40) or (nid == 18 and wname == "text") or (nid == 10 and "chinoll" in wf.get("id", "")):
                default_label = "反向提示词"
                new_title = "反向提示词"
            else:
                default_label = "提示词"
                new_title = "提示词"

        elif wname in ("aspect_ratio", "megapixels"):
            default_label = "画幅比例 (Aspect Ratio)" if wname == "aspect_ratio" else "分辨率百万像素 (Megapixels)"
            new_title = "分辨率选择 (Resolution)"
        elif wname == "vae_name":
            default_label = "视频解码器 (Video Decoder)"
            new_title = "视频解码器 (Video Decoder)"

        label = custom_label or default_label
        if custom_label and wname not in ("width", "height", "batch_size", "length", "aspect_ratio", "megapixels"):
            new_title = custom_label

        generic_titles = {"", "none", "prompt", "cliptextencode", "clip text encode (positive prompt)",
                          "clip text encode (negative prompt)", "clip text encode ( negative prompt)",
                          "primitivestringmultiline", "primitiveint", "emptyflux2latentimage", "emptysd3latentimage",
                          "randomnoise", "basicscheduler", "loadimage", "customcombo", "vaeloader", "load vae",
                          "emptyhunyuanlatentvideo", "wan22imagetovideolatent", "emptyltxvlatentvideo", "ltxvimgtovideo",
                          "createvideo", "ksampler", "samplercustom", "图像尺寸 (image size)"}
        if not is_subgraph and new_title and (not curr_title or curr_lower in generic_titles):
            node["title"] = new_title

        # Set widget label via LiteGraph's canonical backing slot channel:
        # LiteGraph configure() maps:
        #   const input = this.inputs.find((i) => i.widget?.name === w.name);
        #   if (input?.label) w.label = input.label;
        # CRITICAL:
        # 1. NEVER inject a 'widgets' key on node dictionary (destroys live widget class instances).
        # 2. Backing slot in node['inputs'] must carry {"widget": {"name": wname}, "label": label}.
        if label:
            inputs = node.setdefault("inputs", [])
            matched = False
            for slot in inputs:
                if slot.get("widget", {}).get("name") == wname or (slot.get("name") == wname and not slot.get("link")):
                    slot["label"] = label
                    slot.setdefault("widget", {})["name"] = wname
                    matched = True
                    break
            if is_subgraph:
                for sg in (g.get("definitions") or {}).get("subgraphs") or []:
                    if sg.get("id") == ntype:
                        for inp in sg.get("inputs") or []:
                            if inp.get("name") == wname:
                                inp["label"] = label
            elif not matched:
                inputs.append({
                    "name": wname,
                    "type": _slot_type_for(wname, node),
                    "widget": {"name": wname},
                    "label": label,
                    "link": None,
                })


def _bypass_uninstalled_loras(g, wf, aliases):
    """Bypass LoraLoaderModelOnly nodes whose LoRA is absent from the active plan (e.g. baked turbo weights)."""
    if not PLAN.get("models"):
        return
    planned_loras = {
        m["dest"].rsplit("/", 1)[-1]
        for m in PLAN.get("models", [])
        if str(m.get("dest", "")).startswith("loras/")
    }
    planned_loras |= {u.rsplit("/", 1)[-1] for u in (wf.get("loras") or [])}
    planned_loras.update(aliases.values())
    # The four-step Hunyuan sampler requires its LoRA even if the graph arrives before its weights.
    if (wf.get("hy15") or {}).get("lora"):
        planned_loras.add(wf["hy15"]["lora"])

    def _scan(nodes_list):
        for n in nodes_list:
            if n.get("type") == "LoraLoaderModelOnly":
                wvals = n.get("widgets_values") or []
                lname = wvals[0] if wvals and isinstance(wvals[0], str) else ""
                if lname and lname not in planned_loras:
                    n["mode"] = 4  # LiteGraph BYPASS: passes MODEL through and skips LoRA validation

    _scan(g.get("nodes", []))
    for sg in (g.get("definitions") or {}).get("subgraphs") or []:
        _scan(sg.get("nodes", []))


def _attach_controlnet_ref_image(g, wf):
    """Attach a LoadImage node to MiniMaxH3ReferenceToVideo's unlinked ref_images.ref_image_0 in ControlNet workflows."""
    nodes = g.get("nodes")
    if not nodes or not any(n.get("type") == "MiniMaxH3FunControlNetApply" for n in nodes):
        return wf

    ref_node = None
    slot_index = None
    ref_slot = None
    for n in nodes:
        if n.get("type") != "MiniMaxH3ReferenceToVideo":
            continue
        for idx, slot in enumerate(n.get("inputs") or []):
            if slot.get("name") == "ref_images.ref_image_0" and slot.get("link") is None:
                ref_node = n
                slot_index = idx
                ref_slot = slot
                break
        if ref_node is not None:
            break

    if ref_node is None:
        return wf

    new_nid = max([int(n.get("id", 0)) for n in nodes] + [int(g.get("last_node_id", 0))]) + 1
    new_lid = max([int(l[0]) for l in g.get("links", []) if l] + [int(g.get("last_link_id", 0))]) + 1

    ref_pos = ref_node.get("pos")
    ref_x, ref_y = (ref_pos[0], ref_pos[1]) if isinstance(ref_pos, (list, tuple)) and len(ref_pos) >= 2 else (0, 0)

    nodes.append({
        "id": new_nid,
        "type": "LoadImage",
        "title": "参考角色图 (Reference Character)",
        "pos": [ref_x - 360, ref_y],
        "size": [274, 314],
        "flags": {},
        "mode": 0,
        "inputs": [],
        "outputs": [
            {"name": "IMAGE", "type": "IMAGE", "links": [new_lid]},
            {"name": "MASK", "type": "MASK", "links": None},
        ],
        "properties": {"Node name for S&R": "LoadImage"},
        "widgets_values": ["example.png", "image"],
    })
    ref_slot["link"] = new_lid
    g.setdefault("links", []).append([new_lid, new_nid, 0, ref_node["id"], slot_index, "IMAGE"])
    g["last_node_id"] = new_nid
    g["last_link_id"] = new_lid

    app_inputs = list(wf.get("app_inputs") or [])
    if not any(item[:2] == [new_nid, "image"] for item in app_inputs):
        app_inputs.insert(0, [new_nid, "image", "参考角色图 (Reference Character)"])
    return {**wf, "app_inputs": app_inputs}


def _attach_continuation_color_transfer(g, wf):
    """Anchor decoded continuation segments to first_frame inside the subgraph via ComfyUI's built-in ColorTransfer."""
    wid = str(wf.get("id", "")).lower()
    if "extend" not in wid and "continuation" not in wid:
        return wf

    subgraphs = (g.get("definitions") or {}).get("subgraphs") or []
    all_nodes = list(g.get("nodes") or [])
    for sg in subgraphs:
        all_nodes.extend(sg.get("nodes") or [])
    if any(n.get("type") == "ColorTransfer" for n in all_nodes):
        return wf

    for sg in subgraphs:
        nodes = sg.get("nodes") or []
        links = sg.get("links") or []
        if not nodes or not all(isinstance(l, dict) for l in links):
            continue
        by_id = {n.get("id"): n for n in nodes}
        h3_i2v = next((n for n in nodes if n.get("type") == "MiniMaxH3ImageToVideo"), None)
        create_vid = next((n for n in nodes if n.get("type") == "CreateVideo"), None)
        if not h3_i2v or not create_vid:
            continue

        ff_slot = next((s for s in h3_i2v.get("inputs") or [] if s.get("name") == "first_frame"), None)
        if not ff_slot or ff_slot.get("link") is None:
            continue
        links_by_id = {l.get("id"): l for l in links}
        ff_link = links_by_id.get(ff_slot["link"])
        if not ff_link or ff_link.get("origin_id") != -10:
            continue
        ff_origin_slot = ff_link.get("origin_slot")

        img_idx, img_slot = next(
            ((i, s) for i, s in enumerate(create_vid.get("inputs") or []) if s.get("name") == "images"),
            (None, None),
        )
        if img_slot is None or img_slot.get("link") is None:
            continue
        old_lid = img_slot["link"]
        old_link = links_by_id.get(old_lid)
        if not old_link:
            continue
        vae_dec = by_id.get(old_link.get("origin_id"))
        if not vae_dec or vae_dec.get("type") != "VAEDecode":
            continue

        state = sg.setdefault("state", {})
        new_nid = max([int(n.get("id", 0)) for n in nodes] + [int(state.get("lastNodeId", 0))]) + 1
        max_lid = max([int(l.get("id", 0)) for l in links] + [int(state.get("lastLinkId", 0))])
        lid_ref = max_lid + 1
        lid_out = max_lid + 2

        v_pos = vae_dec.get("pos") or [760, 4850]
        c_pos = create_vid.get("pos") or [1090, 4890]
        mid_pos = [int((v_pos[0] + c_pos[0]) / 2), int((v_pos[1] + c_pos[1]) / 2)]

        nodes.append({
            "id": new_nid,
            "type": "ColorTransfer",
            "title": "段间色彩锁定 (Color Transfer Anchor)",
            "pos": mid_pos,
            "size": [270, 150],
            "flags": {},
            "mode": 0,
            "inputs": [
                {"name": "image_target", "type": "IMAGE", "link": old_lid},
                {"name": "image_ref", "type": "IMAGE", "link": lid_ref},
            ],
            "outputs": [
                {"name": "image", "type": "IMAGE", "links": [lid_out]},
            ],
            "properties": {"Node name for S&R": "ColorTransfer"},
            "widgets_values": ["reinhard_lab", "uniform", 0.85],
        })

        old_link["target_id"] = new_nid
        old_link["target_slot"] = 0
        img_slot["link"] = lid_out
        links.extend([
            {"id": lid_ref, "origin_id": -10, "origin_slot": ff_origin_slot, "target_id": new_nid, "target_slot": 1, "type": "IMAGE"},
            {"id": lid_out, "origin_id": new_nid, "origin_slot": 0, "target_id": create_vid["id"], "target_slot": img_idx, "type": "IMAGE"},
        ])
        for sg_inp in sg.get("inputs") or []:
            if ff_slot["link"] in (sg_inp.get("linkIds") or []) or sg_inp.get("name") == "first_frame":
                sg_inp.setdefault("linkIds", []).append(lid_ref)
                break
        state["lastNodeId"] = new_nid
        state["lastLinkId"] = lid_out
        break

    return wf


def _sync_subgraph_override(g, node, widx, new_val):
    """Mirror a top-level SubgraphNode widget override onto its single-widget inner target node."""
    ntype = str(node.get("type") or "")
    if not re.fullmatch(r"[0-9a-f-]{36}", ntype):
        return
    wvals = node.get("widgets_values") or []
    for sg in (g.get("definitions") or {}).get("subgraphs") or []:
        if sg.get("id") != ntype:
            continue
        widget_inputs = [
            inp for inp in (sg.get("inputs") or [])
            if inp.get("type") in ("STRING", "INT", "FLOAT", "BOOLEAN", "COMBO")
        ]
        if len(widget_inputs) != len(wvals) or widx >= len(widget_inputs):
            return
        link_ids = set(widget_inputs[widx].get("linkIds") or [])
        if not link_ids:
            return
        inner_by_id = {sn.get("id"): sn for sn in (sg.get("nodes") or [])}
        for lk in sg.get("links") or []:
            if isinstance(lk, dict) and lk.get("id") in link_ids:
                target = inner_by_id.get(lk.get("target_id"))
                if target and isinstance(target.get("widgets_values"), list) and len(target["widgets_values"]) == 1:
                    target["widgets_values"][0] = new_val


def _apply_proxy_widget_override(g, node, widx, new_val):
    """Apply an override targeting a SubgraphNode whose widgets are backed by properties.proxyWidgets."""
    ntype = str(node.get("type") or "")
    proxy_widgets = (node.get("properties") or {}).get("proxyWidgets")
    if not (re.fullmatch(r"[0-9a-f-]{36}", ntype) and isinstance(proxy_widgets, list) and widx < len(proxy_widgets)):
        return False
    pair = proxy_widgets[widx]
    if not (isinstance(pair, list) and len(pair) >= 2):
        return False
    inner_id = str(pair[0])
    for sg in (g.get("definitions") or {}).get("subgraphs") or []:
        if sg.get("id") != ntype:
            continue
        for sn in sg.get("nodes") or []:
            if str(sn.get("id")) == inner_id:
                wvals = sn.get("widgets_values")
                if isinstance(wvals, list) and len(wvals) == 1:
                    wvals[0] = new_val
                    return True
    return False


TURBO_SHIFT_ON = 5.0    # official Wan 2.2 Lightning 4-step LoRA shift
TURBO_SHIFT_OFF = 8.0   # official Wan 2.2 standard 20-step shift (see vendored flf2v template nodes 73/74)


def _link_turbo_shift_switch(g):
    """Wan 2.2 14B I2V/T2V subgraph templates route the 4-step-LoRA toggle into steps/CFG/model switches but
    leave ModelSamplingSD3.shift hard-wired to 5.0 for both branches. The standard 20-step branch needs 8.0;
    running it at 5.0 with CFG 3.5 on FP8 weights produces banding and identity drift. Add a shift switch
    driven by the same boolean so turbo OFF uses 8.0 and turbo ON keeps 5.0. Returns the number of patched
    subgraphs; graphs without this exact shape are left untouched."""
    patched = 0
    for sg in (g.get("definitions") or {}).get("subgraphs") or []:
        nodes = sg.get("nodes") or []
        links = sg.get("links")
        if not nodes or not isinstance(links, list) or not all(isinstance(l, dict) for l in links):
            continue
        by_id = {n.get("id"): n for n in nodes}
        link_by_id = {l.get("id"): l for l in links}
        samplers = [
            n for n in nodes
            if n.get("type") == "ModelSamplingSD3"
            and not any((s.get("name") == "shift") and s.get("link") is not None for s in (n.get("inputs") or []))
        ]
        if not samplers:
            continue
        cfg_switch = next((
            n for n in nodes
            if n.get("type") == "ComfySwitchNode" and "cfg" in str(n.get("title") or "").lower()
        ), None)
        if not cfg_switch:
            continue
        sw_in = next((s for s in (cfg_switch.get("inputs") or []) if s.get("name") == "switch"), None)
        sw_link = link_by_id.get(sw_in.get("link")) if sw_in else None
        bool_node = by_id.get(sw_link.get("origin_id")) if sw_link else None
        if not bool_node or bool_node.get("type") != "PrimitiveBoolean":
            continue
        if not re.search(r"4\s*steps?|lightning|lora", str(bool_node.get("title") or ""), re.I):
            continue

        state = sg.setdefault("state", {})
        next_nid = max([int(n.get("id", 0)) for n in nodes if isinstance(n.get("id"), int)] + [int(state.get("lastNodeId") or 0)]) + 1
        next_lid = max([int(l.get("id", 0)) for l in links] + [int(state.get("lastLinkId") or 0)]) + 1

        def _new_link(origin_id, origin_slot, target_id, target_slot, ltype):
            nonlocal next_lid
            lid = next_lid
            next_lid += 1
            links.append({"id": lid, "origin_id": origin_id, "origin_slot": origin_slot,
                          "target_id": target_id, "target_slot": target_slot, "type": ltype})
            return lid

        bx, by = (cfg_switch.get("pos") or [0, 0])[:2]
        off_id, on_id, sw_id = next_nid, next_nid + 1, next_nid + 2
        off_lid = _new_link(off_id, 0, sw_id, 0, "FLOAT")
        on_lid = _new_link(on_id, 0, sw_id, 1, "FLOAT")
        bool_lid = _new_link(bool_node["id"], 0, sw_id, 2, "BOOLEAN")
        bool_out = (bool_node.get("outputs") or [{}])[0]
        bool_out["links"] = list(bool_out.get("links") or []) + [bool_lid]

        out_lids = []
        for smp in samplers:
            inputs = smp.setdefault("inputs", [])
            slot_idx = next((i for i, s in enumerate(inputs) if s.get("name") == "shift"), None)
            if slot_idx is None:
                inputs.append({"localized_name": "shift", "name": "shift", "type": "FLOAT",
                               "widget": {"name": "shift"}, "link": None})
                slot_idx = len(inputs) - 1
            lid = _new_link(sw_id, 0, smp["id"], slot_idx, "FLOAT")
            inputs[slot_idx]["link"] = lid
            out_lids.append(lid)

        def _prim(nid, val, dy):
            return {"id": nid, "type": "PrimitiveFloat", "pos": [bx - 400, by + dy], "size": [300, 60],
                    "flags": {}, "mode": 0, "inputs": [], "title": "Float (Shift)",
                    "outputs": [{"localized_name": "FLOAT", "name": "FLOAT", "type": "FLOAT",
                                 "links": [off_lid if nid == off_id else on_lid]}],
                    "properties": {"Node name for S&R": "PrimitiveFloat"}, "widgets_values": [val]}

        nodes.append(_prim(off_id, TURBO_SHIFT_OFF, 200))
        nodes.append(_prim(on_id, TURBO_SHIFT_ON, 280))
        nodes.append({
            "id": sw_id, "type": "ComfySwitchNode", "pos": [bx, by + 220], "size": [270, 130],
            "flags": {}, "mode": 0, "title": "Switch (Shift)",
            "inputs": [
                {"localized_name": "on_false", "name": "on_false", "type": "FLOAT", "link": off_lid},
                {"localized_name": "on_true", "name": "on_true", "type": "FLOAT", "link": on_lid},
                {"localized_name": "switch", "name": "switch", "type": "BOOLEAN",
                 "widget": {"name": "switch"}, "link": bool_lid},
            ],
            "outputs": [{"localized_name": "output", "name": "output", "type": "FLOAT", "links": out_lids}],
            "properties": {"Node name for S&R": "ComfySwitchNode"},
            "widgets_values": [False],
        })
        state["lastNodeId"] = sw_id
        state["lastLinkId"] = next_lid - 1
        patched += 1
    return patched


def _promote_trim_audio_start(g):
    """The official Wan Dancer subgraph exposes TrimAudioDuration.duration but hard-wires start_index to 0, so a
    short clip can only ever use the song's intro. Promote start_index as a subgraph input (and a widget on the
    subgraph instance) so the studio can pick which part of the music drives the dance. Returns patched count;
    graphs that already expose start_index, or have no such subgraph, are left untouched."""
    patched = 0
    subgraphs = {sg.get("id"): sg for sg in (g.get("definitions") or {}).get("subgraphs") or []}
    for inst in g.get("nodes") or []:
        sg = subgraphs.get(inst.get("type"))
        if not sg:
            continue
        links = sg.get("links")
        sg_inputs = sg.get("inputs")
        if not isinstance(links, list) or not all(isinstance(l, dict) for l in links) or not isinstance(sg_inputs, list):
            continue
        if any(i.get("name") == "start_index" for i in sg_inputs):
            continue
        link_by_id = {l.get("id"): l for l in links}
        trim = None
        for n in sg.get("nodes") or []:
            if n.get("type") != "TrimAudioDuration":
                continue
            dur_slot = next((s for s in n.get("inputs") or [] if s.get("name") == "duration"), None)
            dur_link = link_by_id.get(dur_slot.get("link")) if dur_slot else None
            has_start_link = any(s.get("name") == "start_index" and s.get("link") is not None for s in n.get("inputs") or [])
            if dur_link and dur_link.get("origin_id") == -10 and not has_start_link:
                trim = n
                break
        if trim is None:
            continue
        state = sg.setdefault("state", {})
        lid = max([int(l.get("id", 0)) for l in links] + [int(state.get("lastLinkId") or 0)]) + 1
        t_inputs = trim.setdefault("inputs", [])
        t_slot = next((i for i, s in enumerate(t_inputs) if s.get("name") == "start_index"), None)
        if t_slot is None:
            t_inputs.append({"localized_name": "start_index", "name": "start_index", "type": "FLOAT",
                             "widget": {"name": "start_index"}, "link": None})
            t_slot = len(t_inputs) - 1
        t_inputs[t_slot]["link"] = lid
        last_pos = (sg_inputs[-1].get("pos") if sg_inputs else None) or [0, 0]
        sg_inputs.append({"id": str(uuid.uuid4()), "name": "start_index", "type": "FLOAT", "linkIds": [lid],
                          "label": "audio_start", "pos": [last_pos[0], last_pos[1] + 20]})
        links.append({"id": lid, "origin_id": -10, "origin_slot": len(sg_inputs) - 1,
                      "target_id": trim["id"], "target_slot": t_slot, "type": "FLOAT"})
        state["lastLinkId"] = lid
        inst.setdefault("inputs", []).append({"label": "audio_start", "name": "start_index", "type": "FLOAT",
                                             "widget": {"name": "start_index"}, "link": None})
        props = inst.setdefault("properties", {})
        proxy = props.get("proxyWidgets")
        if isinstance(proxy, list):
            proxy.append([str(trim["id"]), "start_index"])
        patched += 1
    return patched


def _apply_hunyuan_video(g, nodes, wf):
    """Configure the primary pass of the HunyuanVideo 1.5 templates from the resolved plan."""
    spec = wf["hy15"]
    t2v = spec["task"] == "t2v"
    links = {link[0]: link for link in g["links"]}

    def node(nid, kind):
        n = nodes.get(nid)
        if not n or n.get("type") != kind:
            raise RuntimeError(f"{wf['id']}: expected {kind} at #{nid} (upstream workflow changed?)")
        return n

    def model_link(target, *sources):
        # Each model input here is slot zero. Check the actual edge before changing its source.
        lid = target["inputs"][0]["link"]
        link = links.get(lid)
        if not link or link[1] not in sources or link[2:6] != [0, target["id"], 0, "MODEL"]:
            raise RuntimeError(f"{wf['id']}: unexpected model input at #{target['id']} (upstream workflow changed?)")
        return link

    loader = node(12, "UNETLoader")
    cache = node(105, "EasyCache")
    shift = node(132 if t2v else 130, "ModelSamplingSD3")
    guider = node(131 if t2v else 129, "CFGGuider")
    scheduler = node(128 if t2v else 126, "BasicScheduler")
    sampler = node(130 if t2v else 128, "KSamplerSelect")
    latent = node(124, "EmptyHunyuanVideo15Latent") if t2v else node(78, "HunyuanVideo15ImageToVideo")
    video = node(101, "CreateVideo")
    if spec["mode"] != "legacy":
        node(129 if t2v else 127, "RandomNoise")["widgets_values"][1] = "randomize"
    source = loader
    if spec["lora"]:
        source = node(148 if t2v else 142, "LoraLoaderModelOnly")
        model_link(source, loader["id"])
        source["mode"] = 0
        source["widgets_values"] = [spec["lora"], spec["lora_strength"]]
        # Tencent-Hunyuan/HunyuanVideo-1.5 (ComfyUI/README.md) recommends temporal_size=4096
        # to avoid artifacts. That's the third widget, followed by temporal_overlap.
        node(120, "VAEDecodeTiled")["widgets_values"][2:4] = [4096, 8]
        if not t2v:
            # The author's local example is absent from the official template asset directory.
            image = node(80, "LoadImage")["widgets_values"]
            if image[0] == "ai-server-2.png":
                image[0] = "video_hunyuan_video_1.5_720p_i2v_input_image.png"
    model_link(cache, source["id"])
    model_link(shift, cache["id"])
    model_link(guider, shift["id"])

    # BasicScheduler computes sigmas from its own model input. Route it through the same
    # sampling patch as CFGGuider, preserving the link ID and its destination socket.
    edge = model_link(scheduler, cache["id"], shift["id"])
    if edge[1] == cache["id"]:
        cache["outputs"][0]["links"].remove(edge[0])
        shift["outputs"][0]["links"].append(edge[0])
        edge[1] = shift["id"]

    loader["widgets_values"][0] = spec["model"]
    cache["mode"] = 0 if spec["cache"] else 4  # LiteGraph bypass; the last widget only controls logging.
    cache["widgets_values"] = [spec["cache_threshold"], spec["cache_start"], spec["cache_end"], False]
    shift["widgets_values"][0] = spec["shift"]
    guider["widgets_values"][0] = spec["cfg"]
    scheduler["widgets_values"][:2] = [spec["scheduler"], spec["steps"]]
    sampler["widgets_values"][0] = spec["sampler"]
    latent["widgets_values"][:3] = [spec["width"], spec["height"], spec["frames"]]
    video["widgets_values"][0] = spec["fps"]


def _hunyuan_model_note(text, task, name, url, size_gb):
    """Update only the original main checkpoint lines, leaving SR and custom links intact."""
    original = f"hunyuanvideo1.5_720p_{task}_fp16.safetensors"
    if name == original:
        return text
    base = "https://huggingface.co/Comfy-Org/HunyuanVideo_1.5_repackaged/resolve/main/split_files/diffusion_models"
    old_link = f"- [{original}]({base}/{original})"
    new_link = f"- [{name}]({url})" if url else f"- `{name}`"
    # Only the Comfy-Org template includes the weight size. The LoRA templates omit it.
    replacements = {
        old_link: new_link,
        old_link + " (15.51 GB)": new_link + (f" ({size_gb} GB)" if size_gb else ""),
        f"│   │      ├── {original}": f"│   │      ├── {name}",
        f"│   │      └── {original}": f"│   │      └── {name}",
    }
    return "\n".join(replacements.get(line, line) for line in text.split("\n"))


def _sync_hunyuan_metadata(g, nodes, wf):
    """Describe the installed graph after all workflow and GPU overrides."""
    g.setdefault("extra", {})["kit_hy15"] = wf["id"]
    loader = nodes[12]
    name = loader["widgets_values"][0]
    # Deferred and custom weights can lack a download URL. Omit the stale FP16 hint
    # instead of offering an unrelated checkpoint in ComfyUI's missing-model dialog.
    model = next((m for m in PLAN.get("models", []) if m.get("dest") == f"diffusion_models/{name}"), {})
    url = model.get("url") or ""
    if not re.fullmatch(r"https://[^\s()<>?#]+", url):
        url = ""
    loader.setdefault("properties", {})["models"] = (
        [{"name": name, "directory": "diffusion_models", "url": url}] if url else []
    )

    # Notes are optional. Match the original text too: custom templates can reuse the same IDs.
    custom = {o["node"] for o in wf.get("overrides", []) if o["widget_index"] == 0}
    for nid, kind in ((104, "MarkdownNote"), (121, "Note"), (122, "MarkdownNote")):
        note = nodes.get(nid, {})
        values = note.get("widgets_values")
        if nid in custom or note.get("type") != kind:
            continue
        if not isinstance(values, list) or not values or not isinstance(values[0], str):
            continue
        if nid == 104:
            values[0] = _hunyuan_model_note(values[0], wf["hy15"]["task"], name, url, model.get("size_gb"))
        elif nid == 121 and values[0] == (
            "EasyCache can speed up this workflow, but it will also sacrifice the video quality. "
            "If you need it, use Ctrl+B to enable."
        ):
            values[0] = ("默认开启 EasyCache。相近步骤会复用计算结果，快速运动时可能丢失细节。"
                         if nodes[105]["mode"] == 0 else "默认关闭 EasyCache。每一步都会重新计算。")
        elif nid == 122:
            intro, separator, reference = values[0].partition("\n\n")
            if intro != ("50 inference steps just take too long to get the final video, so by default we set "
                         "the step to 20 steps. If you want a better quality, please try the original settings below"):
                continue
            steps = nodes[128 if wf["hy15"]["task"] == "t2v" else 126]["widgets_values"][1]
            values[0] = f"此工作流默认采样 {steps} 步。{separator}{reference}"


H3_VIDEO_WORKFLOWS = {"h3-r2v", "h3-i2v", "h3-extend", "h3-controlnet", "h3-t2v",
                      "h3-continue", "h3-extender-latent", "h3-character-swap"}
H3_EDIT_EXTRA_IMAGE_IDS = (63, 64, 65, 66)


def _uses_h3_video_adapter(wf):
    # New templates can still pass through prompts if a custom profile omits the
    # optional enhancer. Old custom copies use the original, unmodified input IDs.
    return wf["id"] in H3_VIDEO_WORKFLOWS and any(
        len(item) >= 2 and str(item[0]) == "9101" and item[1] == "enhance" for item in wf.get("app_inputs", [])
    )


def _uses_h3_edit_adapter(wf):
    # Keep custom copies that still expose node 56 and a single reference image untouched.
    return wf["id"] == "h3-edit" and any(
        len(item) >= 2 and str(item[0]) == "115" and item[1] == "aspect_ratio" for item in wf.get("app_inputs", [])
    )


def _h3_app_id(nid):
    # Profiles permit string IDs. These published graphs use numeric LiteGraph IDs.
    return int(nid) if isinstance(nid, str) and nid.isdecimal() else nid


def _h3_reindex_inputs(g, node):
    slots = {inp["link"]: i for i, inp in enumerate(node["inputs"]) if inp.get("link") is not None}
    for link in g["links"]:
        if link[3] == node["id"]:
            link[4] = slots[link[0]]


def _h3_link(g, src, dst, name):
    """Connect output 0 to an existing named socket, updating both LiteGraph endpoints."""
    slot = next(i for i, inp in enumerate(dst["inputs"]) if inp["name"] == name)
    out = src["outputs"][0]
    g["last_link_id"] += 1
    lid = g["last_link_id"]
    out["links"] = [*(out.get("links") or []), lid]
    dst["inputs"][slot]["link"] = lid
    g["links"].append([lid, src["id"], 0, dst["id"], slot, out["type"]])


def _h3_adapter(g, nid, kind, pos, size, inputs, outputs, values):
    node = {
        "id": nid, "type": kind, "pos": pos, "size": size, "flags": {}, "mode": 0,
        "properties": {"Node name for S&R": kind},
        "inputs": [{"name": name, "type": typ, "link": None} for name, typ in inputs],
        "outputs": [{"name": typ, "type": typ, "links": []} for typ in outputs],
        "widgets_values": values,
    }
    g["nodes"].append(node)
    g["last_node_id"] = max(nid, g["last_node_id"])
    return node


def _h3_subgraph_prompt(g, outer, prompt):
    """Expose the template's existing prompt socket and keep the size links in slot order."""
    sg = next(s for s in g["definitions"]["subgraphs"] if s["id"] == outer["type"])
    # The template omits unconnected proxy widgets from the top-level input array.
    # Restoring the prompt before width/height also moves their target slot numbers.
    original = {inp["name"]: inp for inp in outer["inputs"]}
    outer["inputs"] = []
    for port in sg["inputs"]:
        name = port["name"]
        inp = original.get(name) or {"name": name, "type": port["type"], "widget": {"name": name}, "link": None}
        outer["inputs"].append(inp)
    _h3_reindex_inputs(g, outer)
    outer["widgets_values"][0] = ""
    _h3_link(g, prompt, outer, "prompt")
    # These templates also store independent example values inside their subgraphs.
    _sync_subgraph_override(g, outer, 3, outer["widgets_values"][3])
    for n in sg["nodes"]:
        if n["type"] == "MiniMaxH3ImageToVideo":
            n["widgets_values"][0] = ""


def _h3_extender(g, nodes, prompt, continuation):
    """Use the published motion-reference template for its two distinct native video paths."""
    ext, final = nodes[1], nodes[2]
    values = ext["widgets_values"]
    ext["properties"].pop("h3_project_name", None)
    mp = nodes[30]["widgets_values"][1]
    if continuation:
        # Clip 0 receives the original file-backed VIDEO. GetVideoComponents would
        # decode the whole file and turn it into an unrelated motion reference.
        removed = {28, 29, 30}
        g["nodes"] = [n for n in g["nodes"] if n["id"] not in removed]
        g["links"] = [link for link in g["links"] if link[1] not in removed and link[3] not in removed]
        nodes[27]["outputs"][0]["links"] = []
        ext["type"] = "KitH3Continue"
        ext["properties"] = {"Node name for S&R": ext["type"]}
        ext["size"] = [420, 370]
        ext["inputs"] = ext["inputs"][:4] + [
            {"name": "continue_existing_video", "type": "VIDEO", "link": None},
            {"name": "prompt_text", "type": "STRING", "link": None},
        ]
        ext["outputs"] = ext["outputs"][:1]
        ext["widgets_values"] = [5, int(values[8]), mp, False, values[4], 0, "randomize"]
        ext.pop("widgets_values_named", None)
        _h3_link(g, nodes[27], ext, "continue_existing_video")
        _h3_link(g, prompt, ext, "prompt_text")
        final["widgets_values"][1] = "MiniMax_H3_continue"
    else:
        # Leave the native clip editor and all three motion-reference links intact.
        # The published example predates Extender 3.1.2's lazy FL2VA socket. Without
        # it, audio_vae lands on the wrong port before the editor sorts dynamic refs.
        ports = ext["inputs"]
        ports.insert(3, {"name": "fl2va_model", "type": "MODEL", "shape": 7, "link": None})
        end = next(i for i, port in enumerate(ports) if port.get("widget"))
        ports[end:end] = [{"name": "sigmas", "type": "SIGMAS", "shape": 7, "link": None},
                          {"name": "continue_existing_video", "type": "VIDEO", "shape": 7, "link": None}]
        _h3_reindex_inputs(g, ext)
        values[10:] = [json.dumps({"version": 1, "clips": [{"prompt": "", "duration": 5}]}),
                       "manual", mp, json.dumps({"version": 2, "refs": []})]
        pack = _h3_adapter(g, 9102, "KitH3MotionPrompt", [-1280, 5880], [360, 70],
                           [("text", "STRING")], ["H3_PROMPT_PACK"], [])
        _h3_link(g, prompt, pack, "text")
        _h3_link(g, pack, ext, "prompt_pack")
    # Final Decode's h3_video is a temporary preview. Passing through the returned
    # VIDEO exposes the completed export without invoking a second save or encode.
    final["widgets_values"] = final["widgets_values"][:7]  # discard the obsolete live-preview widget
    final["outputs"] = [{"name": "video", "type": "VIDEO", "links": []},
                        {"name": "editor_batch", "type": "VIDEO_EDITOR_BATCH", "links": []}]
    output = _h3_adapter(g, 9103, "KitH3VideoOutput", [1380, 4350], [260, 70],
                         [("video", "VIDEO")], [], [])
    _h3_link(g, final, output, "video")


def _apply_h3_image_edit(g, wf):
    """Expand official single-slot h3-edit to 5 reference image slots + KitH3Resolution(115)."""
    nodes = {n["id"]: n for n in g["nodes"]}
    required = {32, 34, 45, 48, 56}
    if not required.issubset(nodes):
        missing = sorted(required - nodes.keys())
        raise RuntimeError(f"{wf['id']}: missing required H3 image edit template nodes {missing}")
    # Tradeoff note: official_minimax_h3_image_edit.json is upstream_sha256-locked (last_node_id == 62)
    # where node 56 is ResizeImageMaskNode ("scale total pixels", 4 MP) -> node 48 ("scale to multiple", 32);
    # node IDs 63..74 and 115 are reserved above 62 for slots 2..5 and KitH3Resolution, removing only GetImageSize(50).
    mp = nodes[56]["widgets_values"][1] if len(nodes[56].get("widgets_values") or []) > 1 else 4
    removed = {50}
    removed_links = {link[0] for link in g["links"] if link[1] in removed or link[3] in removed}
    g["nodes"] = [n for n in g["nodes"] if n["id"] not in removed]
    g["links"] = [link for link in g["links"] if link[0] not in removed_links]
    for n in g["nodes"]:
        for inp in n.get("inputs") or []:
            if inp.get("link") in removed_links:
                inp["link"] = None
        for out in n.get("outputs") or []:
            if out.get("links"):
                out["links"] = [lid for lid in out["links"] if lid not in removed_links]

    first = nodes[45]
    first["widgets_values"][0] = ""
    base_x, base_y = first.get("pos") or [50, 680]
    tmpl_up, tmpl_align = nodes[56], nodes[48]
    up_x, up_y = tmpl_up.get("pos") or [520, 860]
    al_x, al_y = tmpl_align.get("pos") or [520, 680]
    raw_refs = [first]
    conditioned_refs = [tmpl_align]
    for offset, nid in enumerate(H3_EDIT_EXTRA_IMAGE_IDS, 1):
        extra = {
            "id": nid,
            "type": "LoadImage",
            "pos": [base_x, base_y + 420 * offset],
            "size": list(first.get("size") or [420, 390]),
            "flags": {},
            "mode": 0,
            "inputs": [],
            "outputs": [
                {"name": "IMAGE", "type": "IMAGE", "links": []},
                {"name": "MASK", "type": "MASK", "links": None},
            ],
            "properties": {"Node name for S&R": "LoadImage"},
            "widgets_values": ["", "image"],
            "widgets_values_named": {"image": "", "upload": "image"},
        }
        up_id = 65 + 2 * offset
        al_id = 66 + 2 * offset
        upscale = {
            "id": up_id,
            "type": "ResizeImageMaskNode",
            "pos": [up_x, up_y + 420 * offset],
            "size": list(tmpl_up.get("size") or [270, 110]),
            "flags": {},
            "mode": 0,
            "inputs": [{"name": "input", "type": "IMAGE,MASK", "link": None}],
            "outputs": [{"name": "resized", "type": "IMAGE", "links": []}],
            "properties": {"Node name for S&R": "ResizeImageMaskNode"},
            "widgets_values": list(tmpl_up["widgets_values"]),
            "widgets_values_named": dict(tmpl_up.get("widgets_values_named") or {
                "resize_type": "scale total pixels",
                "resize_type.megapixels": 4,
                "scale_method": "area",
            }),
        }
        align = {
            "id": al_id,
            "type": "ResizeImageMaskNode",
            "pos": [al_x, al_y + 420 * offset],
            "size": list(tmpl_align.get("size") or [270, 110]),
            "flags": {},
            "mode": 0,
            "inputs": [{"name": "input", "type": "IMAGE,MASK", "link": None}],
            "outputs": [{"name": "resized", "type": "IMAGE", "links": []}],
            "properties": {"Node name for S&R": "ResizeImageMaskNode"},
            "widgets_values": list(tmpl_align["widgets_values"]),
            "widgets_values_named": dict(tmpl_align.get("widgets_values_named") or {
                "resize_type": "scale to multiple",
                "resize_type.multiple": 32,
                "scale_method": "area",
            }),
        }
        g["nodes"].extend((extra, upscale, align))
        g["last_node_id"] = max(al_id, g["last_node_id"])
        _h3_link(g, extra, upscale, "input")
        _h3_link(g, upscale, align, "input")
        raw_refs.append(extra)
        conditioned_refs.append(align)

    textgen = nodes[34]
    existing_tg = {inp["name"] for inp in textgen["inputs"]}
    insert_at = next(
        (i + 1 for i, inp in enumerate(textgen["inputs"]) if inp["name"] == "images.image2"),
        len(textgen["inputs"]),
    )
    added_ports = [
        {"name": f"images.image{i}", "shape": 7, "type": "IMAGE", "link": None}
        for i in range(3, 6) if f"images.image{i}" not in existing_tg
    ]
    if added_ports:
        textgen["inputs"][insert_at:insert_at] = added_ports
        _h3_reindex_inputs(g, textgen)

    sockets = [(f"image_{i}", "IMAGE") for i in range(1, 6)]
    selector = _h3_adapter(g, 115, "KitH3Resolution", [870, 680], [270, 170], sockets, ["INT", "INT"], ["original", mp])
    selector["outputs"] = [
        {"name": "width", "type": "INT", "links": []},
        {"name": "height", "type": "INT", "links": []},
    ]

    cond = nodes[32]
    for i, (raw_ref, cond_ref) in enumerate(zip(raw_refs, conditioned_refs), 1):
        if i > 1:
            _h3_link(g, cond_ref, cond, f"images.image_{i}")
            _h3_link(g, cond_ref, textgen, f"images.image{i}")
        _h3_link(g, raw_ref, selector, f"image_{i}")

    for out_idx, port_name in enumerate(("width", "height")):
        slot = next(i for i, inp in enumerate(cond["inputs"]) if inp["name"] == port_name)
        g["last_link_id"] += 1
        lid = g["last_link_id"]
        selector["outputs"][out_idx]["links"].append(lid)
        cond["inputs"][slot]["link"] = lid
        g["links"].append([lid, selector["id"], out_idx, cond["id"], slot, "INT"])

    # Tradeoff note: follow the same non-strict zip sync as the video branch below so future upstream
    # auxiliary virtual widgets never break graph installation.
    for n in g["nodes"]:
        named = n.get("widgets_values_named")
        if named:
            n["widgets_values_named"] = dict(zip(named, n["widgets_values"]))


def _apply_h3(g, wf):
    wid = wf["id"]
    enhancer = wf.get("h3_enhancer") or {}
    g.setdefault("extra", {})["kit_h3"] = {"id": wid, "enhancer": enhancer}
    if wid not in H3_VIDEO_WORKFLOWS:
        if _uses_h3_edit_adapter(wf):
            _apply_h3_image_edit(g, wf)
        return  # Image templates already have native prompt enhancement.
    nodes = {n["id"]: n for n in g["nodes"]}
    images = []
    for n in nodes.values():
        if n["type"] in ("LoadImage", "LoadVideo"):
            n["widgets_values"][0] = ""
        if n["type"] == "LoadImage":
            images.append(n)
    images.sort(key=lambda n: n["id"])
    sockets = [("image_1", "IMAGE"), ("image_2", "IMAGE")]
    if images:
        selector = nodes[115]
        selector["type"] = "KitH3Resolution"
        selector["properties"] = {"Node name for S&R": selector["type"]}
        selector["inputs"] = [{"name": name, "type": typ, "link": None} for name, typ in sockets]
        # ControlNet can run with a video alone. Keep a fixed default when the image is optional.
        default = selector["widgets_values"][0] if wid == "h3-controlnet" else "original"
        selector["widgets_values"] = [default, selector["widgets_values"][1]]
        for i, image in enumerate(images, 1):
            _h3_link(g, image, selector, f"image_{i}")

    if wid in ("h3-r2v", "h3-controlnet", "h3-character-swap"):
        pos = nodes[138]["pos"]
    elif wid in ("h3-continue", "h3-extender-latent"):
        pos = [-1280, 5060 if wid == "h3-continue" else 5520]
    else:
        pos = [nodes[115]["pos"][0] - 15, nodes[115]["pos"][1] - 370]
    prompt = _h3_adapter(g, 9101, "KitH3Prompt", pos, [340, 300], sockets, ["STRING"],
                         ["", False, enhancer.get("filename", "")])
    for i, image in enumerate(images, 1):
        _h3_link(g, image, prompt, f"image_{i}")
    if wid in ("h3-r2v", "h3-controlnet", "h3-character-swap"):
        # Replace only the source of the existing prompt link, keeping its native destination.
        old = nodes[138]
        g["nodes"].remove(old)
        prompt["outputs"][0]["links"] = old["outputs"][0]["links"]
        for link in g["links"]:
            if link[1] == old["id"]:
                link[1] = prompt["id"]
    elif wid in ("h3-continue", "h3-extender-latent"):
        _h3_extender(g, nodes, prompt, wid == "h3-continue")
    else:
        _h3_subgraph_prompt(g, nodes[140 if wid == "h3-t2v" else 105], prompt)

    # The pinned templates store a second, ordered map of widget values. Sync it
    # after all overrides so neither sample media nor stale GPU defaults can resurface.
    for graph in [g, *(g.get("definitions") or {}).get("subgraphs", [])]:
        for n in graph["nodes"]:
            named = n.get("widgets_values_named")
            if named:
                n["widgets_values_named"] = dict(zip(named, n["widgets_values"]))


def prepare_workflow(wf, data, default_view):
    """Apply workflow overrides and runtime settings, then expose the same graph in App mode."""
    g = png_workflow(data) if wf["format"] == "png" else json.loads(data)
    nodes = {n["id"]: n for n in g.get("nodes", [])}
    # The preset supplies defaults. Explicit profile and GPU widget overrides take precedence
    # (and intentionally run before _apply_h3 so template node 56 overrides propagate into node 115).
    if wf.get("hy15"):
        _apply_hunyuan_video(g, nodes, wf)
    for o in wf.get("overrides", []):
        n = nodes.get(o["node"])
        if not n:
            raise RuntimeError(f"{wf['id']}: override target {o} not found (upstream workflow changed?)")
        wvals = n.get("widgets_values")
        if isinstance(wvals, list) and len(wvals) > o["widget_index"]:
            wvals[o["widget_index"]] = o["value"]
            _sync_subgraph_override(g, n, o["widget_index"], o["value"])
        elif (isinstance(wvals, list) and len(wvals) == o["widget_index"]
              and not re.fullmatch(r"[0-9a-f-]{36}", str(n.get("type") or ""))):
            # Allow appending trailing optional widgets introduced in newer custom node versions
            # without mutating the vendored upstream workflow JSON.
            wvals.append(o["value"])
        elif not _apply_proxy_widget_override(g, n, o["widget_index"], o["value"]):
            raise RuntimeError(f"{wf['id']}: override target {o} not found (upstream workflow changed?)")
    # An explicit empty mapping keeps a selected workflow independent of GPU aliases.
    aliases = wf.get("model_aliases", PLAN.get("model_aliases")) or {}
    remap_models(g, aliases)
    if wf.get("hy15"):
        _sync_hunyuan_metadata(g, nodes, wf)
    _bypass_uninstalled_loras(g, wf, aliases)
    _link_turbo_shift_switch(g)
    _promote_trim_audio_start(g)
    h3_video = _uses_h3_video_adapter(wf)
    h3_edit = _uses_h3_edit_adapter(wf)
    if h3_video or h3_edit:
        wf = {**wf, "app_inputs": [[_h3_app_id(nid), *rest] for nid, *rest in wf["app_inputs"]],
              "app_outputs": [_h3_app_id(nid) for nid in wf.get("app_outputs") or []]}
    wf = _attach_controlnet_ref_image(g, wf)
    wf = _attach_continuation_color_transfer(g, wf)
    if h3_video or h3_edit or (wf.get("h3_enhancer") and wf["id"] not in H3_VIDEO_WORKFLOWS):
        _apply_h3(g, wf)
    decorate_app_nodes(g, wf)
    extra = g.setdefault("extra", {})
    if wf.get("app_outputs") or wf.get("app_inputs"):
        extra["linearData"] = {"inputs": [list(x[:2]) for x in wf.get("app_inputs", [])],
                               "outputs": list(wf.get("app_outputs") or [])}
        extra["linearMode"] = default_view == "app"
    return g


def _ensure_input_assets(g):
    """Ensure any default LoadImage/LoadVideo/LoadAudio asset referenced by an official template exists in ComfyUI/input/."""
    inp_dir = f"{COMFY}/input"
    os.makedirs(inp_dir, exist_ok=True)
    example_png = f"{inp_dir}/example.png"
    for n in g.get("nodes", []):
        if n.get("type") in ("LoadImage", "LoadVideo", "LoadAudio"):
            wvals = n.get("widgets_values") or []
            fname = wvals[0] if wvals and isinstance(wvals[0], str) else ""
            if not fname or "/" in fname or ".." in fname:
                continue
            dst = f"{inp_dir}/{fname}"
            if os.path.exists(dst):
                continue
            try:
                raw = fetch(f"https://raw.githubusercontent.com/Comfy-Org/workflow_templates/main/input/{fname}", timeout=30)
                with open(dst, "wb") as f:
                    f.write(raw)
                continue
            except Exception:
                pass
            if fname.lower().endswith((".png", ".jpg", ".jpeg", ".webp")) and os.path.exists(example_png):
                try:
                    shutil.copyfile(example_png, dst)
                except Exception:
                    pass


def _check_legacy_h3_plugins(wf, g, registry):
    """Check only dependencies of an explicitly requested legacy graph in a mixed preset."""
    if registry is None:
        try:
            registry = json.loads(fetch(f"http://127.0.0.1:{PORT}/object_info", timeout=10))
        except (OSError, ValueError):
            # Older instances may not expose a complete catalog. Keep the boot
            # installation as evidence instead of rejecting a working plugin.
            registry = {}
    error = f"当前实例缺少“{wf['title']}”需要的功能，请重新启动后再试。"
    if not registry or not isinstance(registry, dict):
        if any(not os.path.isdir(f"{COMFY}/custom_nodes/{name}") for name in wf["custom_nodes"]):
            raise RuntimeError(error)
        return {}
    # A plugin might only have imported some of its classes. Check the actual
    # types, regardless of the installation folder, and visit only active subgraphs.
    subs = {s["id"]: s for s in (g.get("definitions") or {}).get("subgraphs", [])}
    seen = set()
    pending = [g]
    while pending:
        for node in pending.pop().get("nodes", []):
            kind = node.get("type")
            if node.get("mode") in (2, 4) or kind in ("Note", "MarkdownNote", "Reroute", "PrimitiveNode"):
                continue  # Bypassed, muted and editor-only nodes never reach the backend.
            if kind in subs:
                if kind not in seen:
                    seen.add(kind)
                    pending.append(subs[kind])
            elif kind not in registry:
                raise RuntimeError(error)
    return registry


def install_workflows(update_default=True):
    d = f"{COMFY}/user/default/workflows"
    os.makedirs(d, exist_ok=True)
    default_file = None
    registry = None
    for wf in PLAN["workflows"]:
        data = wf["inline"].encode() if wf.get("inline") else fetch(wf["url"])
        g = prepare_workflow(wf, data, PLAN.get("default_view", "app"))
        if (PLAN.get("fetch_only") and (PLAN.get("h3_video_adapter") or PLAN.get("h3_image_adapter"))
                and wf.get("custom_nodes") and not _uses_h3_video_adapter(wf)):
            registry = _check_legacy_h3_plugins(wf, g, registry)
        _ensure_input_assets(g)
        for u in wf.get("loras") or []:
            dst = f"{COMFY}/models/loras/{u.rsplit('/', 1)[1]}"
            if not os.path.exists(dst):
                with open(dst + ".part", "wb") as f:
                    f.write(fetch(u, timeout=600))
                os.replace(dst + ".part", dst)
        name = f"{wf['id']}.json"
        wf_dst = f"{d}/{name}"
        with open(wf_dst + ".part", "w", encoding="utf-8") as wf_f:
            json.dump(g, wf_f, ensure_ascii=False)
        os.replace(wf_dst + ".part", wf_dst)
        if wf.get("default"):
            default_file = name
        print(f"  workflow {name} ({wf['title']})", flush=True)
    if update_default:
        workflows_summary = [
            {"id": w["id"], "title": w.get("title", w["id"]), "file": f"{w['id']}.json"}
            for w in PLAN.get("workflows", [])
        ]
        kit_dst = f"{COMFY}/user/default/kit.json"
        with open(kit_dst + ".part", "w", encoding="utf-8") as kit_f:
            json.dump(
                {
                    "profile": PLAN.get("profile"),
                    "default_workflow": default_file,
                    "default_view": PLAN.get("default_view", "app"),
                    "workflows": workflows_summary,
                },
                kit_f,
                ensure_ascii=False,
            )
        os.replace(kit_dst + ".part", kit_dst)
        if default_file and os.path.exists(f"{d}/{default_file}"):
            shutil.copy(f"{d}/{default_file}", f"{COMFY}/default_workflow.json")


def apply_settings():
    p = f"{COMFY}/user/default/comfy.settings.json"
    os.makedirs(os.path.dirname(p), exist_ok=True)
    cur = json.load(open(p)) if os.path.exists(p) else {}
    cur.update(PLAN["comfyui"].get("settings") or {})
    json.dump(cur, open(p, "w"), indent=1)


HEARTBEAT_NODE = '''
import asyncio, json, os, time
from aiohttp import web
from server import PromptServer
HB = "/content/kit_heartbeat"
KIT = "/content/ComfyUI/user/default/kit.json"
COMFY = "/content/ComfyUI"
LOG_DIR = "/content/kit_logs"
LAST_CRASH = "/content/.kit_last_crash.json"


def _read_incremental_lines(path, raw_off, max_chunk=32768):
    if not os.path.isfile(path):
        return [], 0
    try:
        sz = os.path.getsize(path)
    except OSError:
        return [], 0
    try:
        off = int(raw_off)
    except (TypeError, ValueError):
        off = -1
    if off < 0 or off > sz:
        off = max(0, sz - 16384)
    if off >= sz:
        return [], sz
    read_start = max(off, sz - max_chunk)
    try:
        with open(path, "rb") as f:
            f.seek(read_start)
            chunk = f.read(sz - read_start)
    except OSError:
        return [], off
    if not chunk:
        return [], read_start
    last_nl = chunk.rfind(b"\\n")
    if last_nl < 0:
        if len(chunk) < 4096:
            return [], read_start
        consumed = chunk
        next_off = read_start + len(chunk)
    else:
        consumed = chunk[: last_nl + 1]
        next_off = read_start + last_nl + 1
    text = consumed.decode("utf-8", errors="replace")
    lines = []
    for raw_line in text.split("\\n"):
        seg = raw_line.rstrip("\\r").rsplit("\\r", 1)[-1].rstrip()
        if seg:
            lines.append(seg[:1200])
    return lines[-160:], next_off


def _collect_telemetry():
    out = {}
    try:
        mem = {}
        with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 2 and parts[0] in ("MemTotal:", "MemAvailable:"):
                    mem[parts[0][:-1]] = int(parts[1]) * 1024
        tot = mem.get("MemTotal", 0)
        avail = mem.get("MemAvailable", 0)
        if tot > 0:
            out["ram_total_gb"] = round(tot / (1024 ** 3), 2)
            out["ram_avail_gb"] = round(avail / (1024 ** 3), 2)
            out["ram_used_gb"] = round(max(0, tot - avail) / (1024 ** 3), 2)
    except Exception:
        pass
    try:
        import torch
        if torch.cuda.is_available():
            free_b, total_b = torch.cuda.mem_get_info()
            if total_b > 0:
                out["vram_total_gb"] = round(total_b / (1024 ** 3), 2)
                out["vram_used_gb"] = round(max(0, total_b - free_b) / (1024 ** 3), 2)
    except Exception:
        pass
    return out


@PromptServer.instance.routes.post("/kit/heartbeat")
@PromptServer.instance.routes.get("/kit/heartbeat")
async def _hb(request):
    try:
        open(HB, "w").write(str(time.time()))
        if request.method == "POST" and request.can_read_body:
            data = await request.json()
            if isinstance(data, dict) and data.get("max_session_s"):
                ms = float(data["max_session_s"])
                if ms > 0:
                    tmp_ms = "/content/.max_session_s.tmp"
                    open(tmp_ms, "w").write(str(ms))
                    os.replace(tmp_ms, "/content/.max_session_s")
    except Exception:
        pass
    return web.json_response({"ok": True})


@PromptServer.instance.routes.get("/kit/logs")
async def _kit_logs(request):
    try:
        open(HB, "w").write(str(time.time()))
    except Exception:
        pass
    c_off_raw = request.query.get("comfy_off", "0")
    w_off_raw = request.query.get("wd_off", "0")
    comfy_lines, next_c_off = _read_incremental_lines(f"{LOG_DIR}/comfyui.log", c_off_raw)
    wd_lines, next_w_off = _read_incremental_lines(f"{LOG_DIR}/watchdog.log", w_off_raw)
    last_crash = None
    if os.path.isfile(LAST_CRASH):
        try:
            last_crash = json.loads(open(LAST_CRASH, "r", encoding="utf-8", errors="replace").read())
        except Exception:
            last_crash = None
    return web.json_response({
        "ok": True,
        "comfy_lines": comfy_lines,
        "comfy_off": next_c_off,
        "watchdog_lines": wd_lines,
        "wd_off": next_w_off,
        "telemetry": _collect_telemetry(),
        "last_crash": last_crash,
    })

# ComfyUI removes a socket by client id when its reader exits. After a
# reconnect that id may already belong to a newer reader. Keep only the
# latest live registration, including the negotiated preview capabilities.
_kit_rejoined = {}
_kit_previous_readers = {}


def _resume_progress(sid, ws):
    server = PromptServer.instance
    if ws.closed or _kit_rejoined.get(sid, (None,))[0] is not ws or server.sockets.get(sid) is not ws:
        return
    # The pinned native server negotiates feature_flags in place.
    _kit_rejoined[sid] = (ws, getattr(server, "sockets_metadata", {}).get(sid))
    try:
        if server.client_id != sid or server.last_node_id is None:
            return
        from comfy_execution.progress import get_progress_state
        state = get_progress_state()
        running, _ = server.prompt_queue.get_current_queue_volatile()
        if not any(item[1] == state.prompt_id and item[3].get("client_id") == sid for item in running):
            return
        # Use the installed version's own serializer and workflow metadata.
        # Replaying execution_start would erase progress for a running job.
        state.handlers["webui"]._send_progress_state(state.prompt_id, state.nodes.copy())
    except Exception:
        # Older custom builds may only support the regular live messages.
        # A missing snapshot must never interrupt the native connection.
        pass


async def _ws_prepared(request, response):
    sid = request.query.get("clientId")
    if sid and request.path in ("/ws", "/api/ws") and isinstance(response, web.WebSocketResponse):
        previous = getattr(PromptServer.instance, "sockets", {}).get(sid)
        if previous is not None and previous.task is not None:
            # The first native connection can have a server-assigned id that
            # was not present in the request URL.
            _kit_previous_readers[previous.task] = sid
        # Record ownership before prepare() returns. An old reader can pop the
        # new registration before the next event loop callback has run.
        _kit_rejoined[sid] = (response, {"feature_flags": {}})
        asyncio.get_running_loop().call_soon(_resume_progress, sid, response)


def _repair_rejoins(request):
    sid = _kit_previous_readers.pop(request.task, None) or request.query.get("clientId")
    current = _kit_rejoined.get(sid)
    if not current:
        return
    server = PromptServer.instance
    ws, metadata = current
    if ws.closed or ws.task is request.task:
        del _kit_rejoined[sid]
    elif ws.prepared and sid not in server.sockets:
        server.sockets[sid] = ws
        if metadata is not None and hasattr(server, "sockets_metadata"):
            server.sockets_metadata[sid] = metadata


@web.middleware
async def _touch_hb_mw(request, handler):
    # A watchdog probing its own queue is not evidence that the gate is alive.
    if request.path == "/prompt" and request.query.get("kit_watchdog") == "1":
        return await handler(request)
    try:
        open(HB, "w").write(str(time.time()))
    except Exception:
        pass
    if request.path in ("/ws", "/api/ws"):
        try:
            return await handler(request)
        finally:
            _repair_rejoins(request)
    return await handler(request)

try:
    if hasattr(PromptServer.instance, "app") and _touch_hb_mw not in PromptServer.instance.app.middlewares:
        PromptServer.instance.app.middlewares.append(_touch_hb_mw)
        PromptServer.instance.app.on_response_prepare.append(_ws_prepared)
except Exception:
    pass

@PromptServer.instance.routes.get("/kit/info")
async def _info(request):
    # On a page reload the native socket can receive its first snapshot before
    # the embedded editor has subscribed. Retry once on the existing bootstrap
    # request, sending only to the same live socket, not the HTTP caller.
    sid = request.headers.get("X-Kit-Progress")
    if sid and sid in _kit_rejoined:
        _resume_progress(sid, _kit_rejoined[sid][0])
    return web.json_response(json.load(open(KIT)) if os.path.exists(KIT) else {})

@PromptServer.instance.routes.get("/kit/workflow")
async def _default_wf(request):
    p = f"{COMFY}/default_workflow.json"
    if os.path.exists(p):
        return web.FileResponse(p, headers={"Content-Type": "application/json", "Cache-Control": "no-cache"})
    return web.Response(status=404, text="default workflow not found")

@PromptServer.instance.routes.get("/kit/workflows/{name:.*}")
async def _named_wf(request):
    name = request.match_info["name"]
    p = f"{COMFY}/user/default/workflows/{name}"
    if os.path.exists(p):
        return web.FileResponse(p, headers={"Content-Type": "application/json", "Cache-Control": "no-cache"})
    return web.Response(status=404, text="workflow not found")

@PromptServer.instance.routes.get("/api/userdata/workflows/{name:.*}")
@PromptServer.instance.routes.get("/userdata/workflows/{name:.*}")
async def _subpath_wf(request):
    name = request.match_info["name"]
    p = f"{COMFY}/user/default/workflows/{name}"
    if os.path.exists(p):
        return web.FileResponse(p, headers={"Content-Type": "application/json", "Cache-Control": "no-cache"})
    return web.Response(status=404, text="workflow not found")

NODE_CLASS_MAPPINGS = {}
WEB_DIRECTORY = "./web"
'''

KIT_JS = r'''
import { app } from "../../scripts/app.js";

app.registerExtension({
  name: "kit.init",
  async setup() {
    // Defer execution so ComfyUI can finish constructing LGraphCanvas and mounting the DOM
    setTimeout(async () => {
      try {
        // The embedded studio bootstraps its own graph. Do not race it with
        // a second default load that can replace the user's first edits.
        if (window.self !== window.top && window.__kitBridge) return;
        const info = await (await fetch("/kit/info")).json();
        if (!info.default_workflow) return;
        const curNodes = app.graph?._nodes || app.graph?.nodes || [];
        if (window.__kitLoadedWf === info.default_workflow && curNodes.length > 0) return;

        // Poll until canvas and graph are fully initialized by ComfyUI
        for (let i = 0; i < 60; i++) {
          if (app.canvas && app.graph && (app.canvas.canvas || document.querySelector("canvas"))) break;
          await new Promise(r => setTimeout(r, 100));
        }
        if (!app.canvas || !app.graph) return;
        const afterWaitNodes = app.graph?._nodes || app.graph?.nodes || [];
        if (window.__kitLoadedWf === info.default_workflow && afterWaitNodes.length > 0) return;

        let res = await fetch("/kit/workflow");
        if (!res.ok) res = await fetch("/kit/workflows/" + encodeURIComponent(info.default_workflow));
        if (!res.ok) res = await fetch("/default_workflow");
        if (!res.ok) res = await fetch("/api/userdata/workflows/" + encodeURIComponent(info.default_workflow));
        if (res.ok) {
          const wf = await res.json();
          const hasMdNote = Array.isArray(wf?.nodes) && wf.nodes.some(n => n && n.type === "MarkdownNote");
          for (let j = 0; j < 40; j++) {
            const reg = window.LiteGraph?.registered_node_types || window.comfyAPI?.litegraph?.LiteGraph?.registered_node_types;
            if (reg && Object.keys(reg).length > 0 && (!hasMdNote || reg.MarkdownNote)) break;
            await new Promise(r => setTimeout(r, 150));
          }
          if (window.self !== window.top && window.__kitBridge) return;
          await app.loadGraphData(wf, true, true, info.default_workflow);
          window.__kitLoadedWf = info.default_workflow;
          sessionStorage.setItem("kit.loaded_wf", info.default_workflow);
          if (info.default_view === "app") {
            setTimeout(async () => {
              try {
                const isLinear = !!document.querySelector('[data-testid="linear-workspace-column"], [data-testid="linear-mode"], .linear-mode')
                  || !!document.querySelector('[data-testid="view-mode-toggle"] button[aria-haspopup="menu"] [class*="panels-top-left"]');
                if (!isLinear) {
                  await app.extensionManager.command.execute("Comfy.ToggleLinear");
                }
              } catch (e) {}
            }, 300);
          }
        }
      } catch (e) {
        console.warn("[kit.init]", e);
      }
    }, 600);
  }
});
'''


def _h3_videos():
    return {w["id"] for w in PLAN.get("workflows", []) if _uses_h3_video_adapter(w)}


def _h3_multi_edits():
    return {w["id"] for w in PLAN.get("workflows", []) if _uses_h3_edit_adapter(w)}


def _check_running_h3_nodes(videos, edits=()):
    """Installed Python files do not add nodes to an already running ComfyUI process."""
    names = set()
    if videos:
        names.add("KitH3Prompt")
    if edits or (videos & {"h3-r2v", "h3-i2v", "h3-extend", "h3-controlnet", "h3-character-swap"}):
        names.add("KitH3Resolution")
    if videos & {"h3-continue", "h3-extender-latent"}:
        names.update(("MiniMaxH3Extender", "MiniMaxH3MotionContextDiskFinalDecode", "KitH3VideoOutput"))
    if "h3-continue" in videos:
        names.add("KitH3Continue")
    if "h3-extender-latent" in videos:
        names.add("KitH3MotionPrompt")
    edit_err_msg = "当前实例尚未加载新版多图编辑节点，请重新启动后再试。"
    err_msg = edit_err_msg if edits and not videos else "当前实例尚未加载新版视频功能，请重新启动后再试。"
    for name in sorted(names):
        info = json.loads(fetch(f"http://127.0.0.1:{PORT}/object_info/{name}", timeout=10))
        if name not in info:
            raise RuntimeError(err_msg)
        if edits and name == "KitH3Resolution":
            spec = info.get(name)
            # Tradeoff note: degrade-allow simplified object_info entries lacking an "input" dict
            # (e.g. minimal stubs); live ComfyUI always emits dict input.optional for KitH3Resolution.
            if isinstance(spec, dict) and isinstance(spec.get("input"), dict):
                optional = (spec.get("input") or {}).get("optional") or {}
                if "image_5" not in optional:
                    raise RuntimeError(edit_err_msg)


def _install_h3_nodes(base):
    # The gate ships both modules beside this file in the startup tarball. Keep
    # setup.py importable on its own for live fetch scripts and non-H3 profiles.
    package = f"{base}/kit_h3"
    os.makedirs(package, exist_ok=True)
    for filename in ("h3_nodes.py", "h3_prompt.py"):
        shutil.copyfile(os.path.join(os.path.dirname(__file__), filename), f"{package}/{filename}")
    with open(f"{package}/__init__.py", "w", encoding="utf-8") as f:
        f.write("from .h3_nodes import NODE_CLASS_MAPPINGS, register_video_probe\n"
                "from .h3_prompt import KitH3Prompt\n"
                "NODE_CLASS_MAPPINGS = {**NODE_CLASS_MAPPINGS, 'KitH3Prompt': KitH3Prompt}\n"
                "register_video_probe()\n")


def install_custom_nodes():
    base = f"{COMFY}/custom_nodes"
    os.makedirs(f"{base}/kit_heartbeat/web", exist_ok=True)
    open(f"{base}/kit_heartbeat/__init__.py", "w").write(HEARTBEAT_NODE)
    open(f"{base}/kit_heartbeat/web/kit.js", "w").write(KIT_JS)
    # A mixed preset may boot with just its legacy graph. Python nodes must be
    # registered before ComfyUI starts, even when their weights and graphs wait.
    if not PLAN.get("fetch_only") and (
        PLAN.get("h3_video_adapter") or PLAN.get("h3_image_adapter") or _h3_videos() or _h3_multi_edits()
    ):
        _install_h3_nodes(base)
    newly_installed = []
    for n in PLAN.get("custom_nodes", []):
        dst = f"{base}/{n['id']}"
        if os.path.isdir(dst):
            continue
        if n["url"].startswith("https://huggingface.co/"):
            repo = n["url"].split("huggingface.co/", 1)[1].strip("/")
            from huggingface_hub import snapshot_download
            tmp = snapshot_download(repo, allow_patterns=[f"{n['subdir']}/*"] if n.get("subdir") else None,
                                    revision=n.get("ref") or None, local_dir=f"/content/hf/node_{n['id']}")
            shutil.copytree(os.path.join(tmp, n.get("subdir") or ""), dst)
        else:
            sh(f"git clone -q {n['url']} {dst}" + (f" && cd {dst} && git checkout -q {n['ref']}" if n.get("ref") else ""))
            if n.get("subdir"):
                inner = f"{dst}.tmp"
                os.rename(dst, inner)
                shutil.copytree(f"{inner}/{n['subdir']}", dst)
                shutil.rmtree(inner)
        if os.path.exists(f"{dst}/requirements.txt"):
            sh(f"uv pip install --system -q -r {dst}/requirements.txt || pip install -q -r {dst}/requirements.txt", check=False)
        newly_installed.append(n["id"])
    return newly_installed


def start_tunnel(force_activate=False):
    os.makedirs(LOG, exist_ok=True)
    tok = os.environ.get("CF_TUNNEL_TOKEN", "").strip()
    if tok:
        fd = os.open("/content/.cf_token", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(tok)
        os.chmod("/content/.cf_token", 0o600)
    has_token_file = os.path.exists("/content/.cf_token")
    if force_activate:
        with open("/content/.tunnel_enabled", "w") as f:
            f.write("1")
    if PLAN.get("defer_tunnel") and not os.path.exists("/content/.tunnel_enabled"):
        print("Deferring cloudflared tunnel startup until manual upgrade switch.", flush=True)
        return
    sh("pkill -f 'cloudflared tunnel' || true", check=False, quiet=True)
    if not has_token_file:
        if force_activate:
            fail("CF_TUNNEL_TOKEN missing on standby VM (/content/.cf_token not found)")
        print("WARNING: no CF_TUNNEL_TOKEN; ComfyUI is only reachable inside the VM", flush=True)
        return
    if force_activate and not shutil.which("cloudflared"):
        fail("cloudflared binary missing on standby VM")
    cf_log = f"{LOG}/cloudflared.log"
    subprocess.Popen(["bash", "-lc", f"nohup cloudflared tunnel --protocol http2 --no-autoupdate run --token-file /content/.cf_token "
                                     f"> {cf_log} 2>&1 &"])
    if force_activate:
        alive = False
        for step in range(20):
            time.sleep(0.4)
            alive = os.system("pgrep -f 'cloudflared tunnel' > /dev/null") == 0
            if step >= 3 and not alive:
                tail = ""
                try:
                    if os.path.exists(cf_log):
                        tail = open(cf_log, errors="replace").read()[-240:].strip()
                except Exception:
                    pass
                fail(f"cloudflared exited during tunnel activation: {tail or 'process dead'}")
            try:
                if alive and os.path.exists(cf_log):
                    txt = open(cf_log, errors="replace").read()
                    if "Registered tunnel connection" in txt or "Connection " in txt:
                        break
            except Exception:
                pass
        if os.system("pgrep -f 'cloudflared tunnel' > /dev/null") != 0:
            fail("cloudflared failed to stay running after tunnel activation")


def _active_plan():
    p = os.environ.get("KIT_PLAN", _PLAN_PATH)
    if p and os.path.isfile(p):
        try:
            with open(p, "r", encoding="utf-8") as f:
                loaded = json.load(f)
            if isinstance(loaded, dict) and loaded.get("comfyui"):
                return loaded
        except Exception:
            pass
    return PLAN


def comfy_cmd():
    plan_now = _active_plan()
    comfy_cfg = plan_now.get("comfyui") or {}
    args = ["python", "main.py", "--listen", "127.0.0.1", "--port", str(PORT), "--disable-auto-launch"]
    emp = comfy_cfg.get("extra_model_paths")
    if emp:
        path = f"{COMFY}/extra_model_paths.kit.yaml"
        json.dump(emp, open(path, "w"))  # JSON is valid YAML
        args += ["--extra-model-paths-config", path]
    args += list(comfy_cfg.get("args") or [])
    return args


def _is_comfy_busy() -> bool | None:
    try:
        import urllib.request
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/prompt?kit_watchdog=1", timeout=3) as r:
            data = json.loads(r.read())
            remaining = data["exec_info"]["queue_remaining"]
            if type(remaining) is int and remaining >= 0:
                return remaining > 0
    except Exception:
        pass
    return None


WATCHDOG_PID_FILE = "/content/.kit_watchdog.pid"
SWITCH_LOCK_FILE = "/content/.kit_switching"
LAST_CRASH_FILE = "/content/.kit_last_crash.json"
WATCHDOG_POLL_S = 10
MAX_COMFY_REVIVES_IN_WINDOW = 3
COMFY_REVIVE_WINDOW_S = 300


def _comfy_proc_alive() -> bool:
    return os.system("pgrep -f 'main.py --listen' > /dev/null 2>&1") == 0


def _tail_log_lines(path: str, max_lines: int = 20) -> list[str]:
    if not os.path.isfile(path):
        return []
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            sz = f.tell()
            f.seek(max(0, sz - 16384))
            raw = f.read().decode("utf-8", errors="replace")
        out = []
        for ln in raw.split("\n"):
            s = ln.rstrip("\r").rsplit("\r", 1)[-1].strip()
            if s:
                out.append(s[:600])
        return out[-max_lines:]
    except OSError:
        return []


def _diagnose_comfy_crash(log_path: str) -> tuple[str, list[str]]:
    tail = _tail_log_lines(log_path, max_lines=20)
    joined = "\n".join(tail).lower()
    dmesg_oom = False
    try:
        res = subprocess.run(
            ["bash", "-lc", "dmesg -T 2>/dev/null | grep -iE 'oom|killed process|out of memory' | tail -3"],
            capture_output=True, timeout=3, check=False,
        )
        dmesg_txt = (res.stdout or b"").decode("utf-8", errors="replace").lower()
        if dmesg_txt and any(k in dmesg_txt for k in ("killed process", "out of memory", "oom")):
            dmesg_oom = True
    except Exception:
        pass
    avail_gb = round(mem_available() / (1024 ** 3), 2)
    if "cuda out of memory" in joined or "torch.outofmemoryerror" in joined:
        reason = "GPU 显存耗尽 (CUDA Out of Memory)"
    elif dmesg_oom or "can't allocate memory" in joined or "defaultcpuallocator" in joined or "memoryerror" in joined:
        reason = "主机系统内存耗尽被终止 (Linux OOM / MemoryError)"
    elif "traceback (most recent call last)" in joined or "segmentation fault" in joined:
        reason = "Python 运行异常或扩展崩溃退出"
    else:
        reason = f"进程被系统强制终止 (疑似主机内存峰值耗尽 SIGKILL，当前剩余可用内存 {avail_gb} GB)"
    return reason, tail[-8:]


def _launch_comfy_background(append_log: bool = False):
    cfg = (_active_plan().get("comfyui")) or {}
    cenv = {**os.environ, **{k: str(v) for k, v in (cfg.get("env") or {}).items()}}
    cenv.pop("CF_TUNNEL_TOKEN", None)
    cenv.pop("HF_TOKEN", None)
    os.makedirs(LOG, exist_ok=True)
    mode = "a" if append_log else "w"
    log_fh = open(f"{LOG}/comfyui.log", mode, encoding="utf-8", errors="replace")
    if append_log:
        log_fh.write(f"\n--- [watchdog] restarting ComfyUI at {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
        log_fh.flush()
    return subprocess.Popen(
        comfy_cmd(), cwd=COMFY, env=cenv, stdout=log_fh, stderr=subprocess.STDOUT, start_new_session=True
    )


def check_and_revive_comfyui(revive_timestamps: list[float], now_fn=time.time) -> str:
    """Check if ComfyUI died outside an in-place switch; diagnose and auto-revive with rate limiting."""
    if os.path.exists(SWITCH_LOCK_FILE):
        return "switching"
    if _comfy_proc_alive() or up():
        return "alive"
    now = float(now_fn())
    reason, tail = _diagnose_comfy_crash(f"{LOG}/comfyui.log")
    avail_gb = round(mem_available() / (1024 ** 3), 2)
    revive_timestamps[:] = [t for t in revive_timestamps if now - t < COMFY_REVIVE_WINDOW_S]
    attempt = len(revive_timestamps) + 1
    crash_record = {
        "ts": round(now, 3),
        "reason": reason,
        "mem_avail_gb": avail_gb,
        "revive_attempt": attempt,
        "tail": tail,
    }
    try:
        tmp_c = f"{LAST_CRASH_FILE}.tmp"
        with open(tmp_c, "w", encoding="utf-8") as f:
            json.dump(crash_record, f, ensure_ascii=False)
        os.replace(tmp_c, LAST_CRASH_FILE)
    except OSError:
        pass

    if len(revive_timestamps) >= MAX_COMFY_REVIVES_IN_WINDOW:
        print(
            f"[watchdog] ERROR ComfyUI 5分钟内连续异常退出已达 {MAX_COMFY_REVIVES_IN_WINDOW} 次 ({reason})，"
            "已停止自动拉起以防死循环，请检查工作流配置或手动重启实例",
            flush=True,
        )
        return "rate_limited"

    revive_timestamps.append(now)
    print(
        f"[watchdog] ERROR ComfyUI 进程异常退出 ({reason}，当前可用系统内存 {avail_gb} GB)，"
        f"正在自动重启恢复服务 (第 {attempt}/{MAX_COMFY_REVIVES_IN_WINDOW} 次)…",
        flush=True,
    )
    t_rev = now_fn()
    try:
        _launch_comfy_background(append_log=True)
    except Exception as exc:  # noqa: BLE001
        print(f"[watchdog] ERROR 自动启动 ComfyUI 进程失败: {exc!r}", flush=True)
        return "spawn_failed"

    for _ in range(45):
        if os.path.exists(SWITCH_LOCK_FILE):
            return "switching"
        if up():
            dt = round(max(0.1, float(now_fn()) - float(t_rev)), 1)
            print(f"[watchdog] INFO ComfyUI 自动重启成功，服务已恢复就绪 (耗时 {dt}s)", flush=True)
            return "revived"
        time.sleep(1)
    print("[watchdog] WARN ComfyUI 自动重启已发起，等待端口 8188 完成初始化…", flush=True)
    return "booting"


def _watchdog_running():
    try:
        pid = int(open(WATCHDOG_PID_FILE).read().strip())
        os.kill(pid, 0)
        return True
    except Exception:
        return False


def stop_watchdog():
    try:
        if os.path.isfile(WATCHDOG_PID_FILE):
            pid = int(open(WATCHDOG_PID_FILE).read().strip())
            if pid != os.getpid():
                try:
                    os.kill(pid, signal.SIGTERM)
                except OSError:
                    pass
            os.unlink(WATCHDOG_PID_FILE)
    except Exception:
        pass


def spawn_watchdog(restart: bool = False) -> bool:
    """Run the gate-loss & auto-revive watchdog in its own process.

    The watchdog has to outlive setup.py: setup.py returns as soon as ComfyUI is ready so the
    Jupyter kernel stays free for follow-up execs (the gate's heartbeat and the on-demand fetch
    both need the kernel). A separate process keeps the cost guard alive.
    """
    if restart:
        stop_watchdog()
    elif _watchdog_running():
        return True
    os.makedirs(LOG, exist_ok=True)
    # Preserve original session T0 across in-place switches
    prev_t0 = os.environ.get("KIT_T0")
    t0_str = str(prev_t0) if prev_t0 else str(T0)
    env = {**os.environ, "KIT_WATCHDOG_ONLY": "1", "KIT_T0": t0_str}
    try:
        p = subprocess.Popen([sys.executable, os.path.abspath(__file__)], env=env,
                             stdout=open(f"{LOG}/watchdog.log", "w"), stderr=subprocess.STDOUT,
                             start_new_session=True)
        try:
            open(WATCHDOG_PID_FILE, "w").write(str(p.pid))
        except OSError:
            pass
        return True
    except Exception as e:  # noqa: BLE001
        print(f"[watchdog] spawn failed: {e!r}", flush=True)
        return False


def watchdog():
    lost = PLAN.get("watchdog_gate_lost_min", 20) * 60
    max_s = PLAN.get("max_session_hours", 7) * 3600
    t0 = float(os.environ.get("KIT_T0", T0))
    open(HB_FILE, "w").write(str(time.time()))
    consecutive_overdue = 0
    last_hb_eval = time.time()
    revive_timestamps: list[float] = []
    while True:
        time.sleep(WATCHDOG_POLL_S)
        # Revive cloudflared if process died (only once tunnel activation is enabled)
        tunnel_active = (not PLAN.get("defer_tunnel")) or os.path.exists("/content/.tunnel_enabled")
        if tunnel_active and os.path.exists("/content/.cf_token") and os.system("pgrep -f 'cloudflared tunnel' > /dev/null") != 0:
            print("[watchdog] WARN cloudflared died; restarting tunnel", flush=True)
            start_tunnel()

        # Diagnose & auto-revive ComfyUI if main.py exited unexpectedly (e.g. Linux OOM SIGKILL)
        check_and_revive_comfyui(revive_timestamps)

        try:
            if os.path.exists("/content/.max_session_s"):
                dyn_s = float(open("/content/.max_session_s").read().strip())
                if dyn_s > max_s:
                    max_s = dyn_s
        except Exception:
            pass

        now = time.time()
        # Only the gate knows about input staging, durable jobs, output copies and the
        # visible countdown. A fresh heartbeat lets it finish all four past the limit.
        if now - last_hb_eval < 60:
            continue
        last_hb_eval = now

        try:
            last = float(open(HB_FILE).read())
        except Exception:
            last = t0

        # Gate heartbeat check with two-phase verification (2 次检测)
        expired = now - t0 >= max_s
        if now - last > lost or (expired and now - last > 150):
            busy = _is_comfy_busy()
            if busy or (busy is None and now - last <= lost):
                print("[watchdog] INFO queue busy or unconfirmed; deferring VM release", flush=True)
                consecutive_overdue = 0
                continue

            # A dead backend and a lost gate must not leave a paid VM running forever.
            # Require two separate checks even when the local queue cannot be read.
            consecutive_overdue += 1
            print(f"[watchdog] WARN gate heartbeat overdue check ({consecutive_overdue}/2)", flush=True)
            if consecutive_overdue < 2:
                continue

            print("[watchdog] ERROR gate lost confirmed after 2 consecutive checks; releasing VM", flush=True)
            break
        else:
            consecutive_overdue = 0

    subprocess.run(["bash", "-lc", "pkill -f cloudflared; pkill -f 'main.py --listen'"])
    try:
        from google.colab import runtime
        runtime.unassign()
    except Exception as e:
        open(f"{LOG}/watchdog.err", "w").write(repr(e))


def smoke_prompt(d):
    """Accept a bare API graph or a /prompt request body ({"prompt": {...}, ...}, as some repos ship it)."""
    if isinstance(d, dict) and isinstance(d.get("prompt"), dict):
        return d["prompt"]
    return d


def smoke():
    api = smoke_prompt(json.loads(fetch(PLAN["smoke"]["api_url"])))
    remap_models(api, PLAN.get("model_aliases") or {})
    req = urllib.request.Request(f"http://127.0.0.1:{PORT}/prompt", data=json.dumps({"prompt": api}).encode(),
                                 headers={"Content-Type": "application/json"})
    try:
        r = json.load(urllib.request.urlopen(req, timeout=30))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"prompt rejected ({e.code}): {e.read().decode(errors='replace')[:600]}") from None
    if "prompt_id" not in r:
        raise RuntimeError(f"prompt rejected: {json.dumps(r)[:500]}")
    pid = r["prompt_id"]
    deadline = time.time() + PLAN["smoke"].get("timeout_s", 600)
    while time.time() < deadline:
        time.sleep(2)
        h = json.load(urllib.request.urlopen(f"http://127.0.0.1:{PORT}/history/{pid}", timeout=10))
        if pid in h:
            st = h[pid].get("status", {})
            if st.get("status_str") == "error":
                raise RuntimeError(json.dumps(st.get("messages"))[:800])
            if any(o.get("images") or o.get("videos") or o.get("gifs") for o in h[pid].get("outputs", {}).values()):
                return
    raise RuntimeError("timeout waiting for smoke image")


def fetch_only():
    """On-demand download on a running VM (gate: POST /_gate/fetch). No KIT_STAGE lines: the session state
    stays `ready`; progress arrives as KIT_PROGRESS, the result as KIT_FETCHED / KIT_FETCH_FAILED."""
    os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"
    os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "1"
    os.environ["HF_HUB_DISABLE_XET"] = "1"
    os.environ["KIT_DL_CONNS"] = str(PLAN.get("download_connections", 8))
    if PLAN.get("xet_high_performance", True):
        os.environ["HF_XET_HIGH_PERFORMANCE"] = "1"  # only bites on the huggingface_hub fallback path
    ids = PLAN.get("fetch_ids") or [w["id"] for w in PLAN["workflows"]]
    dl = None
    try:
        videos = _h3_videos()
        edits = _h3_multi_edits()
        if videos or edits:
            _check_running_h3_nodes(videos, edits)
        store = setup_model_store(PLAN)
        if store and not os.path.islink(f"{COMFY}/models"):
            point_models_to(store)
        newly_installed_nodes = []
        is_h3_fetch = bool(videos or edits or PLAN.get("h3_video_adapter") or PLAN.get("h3_image_adapter"))
        if PLAN["workflows"]:
            # H3 presets pre-install optional custom_nodes on boot and verify live registration via
            # `_check_legacy_h3_plugins` / `_check_running_h3_nodes` instead of hot-reloading Python.
            if not is_h3_fetch:
                newly_installed_nodes = list(install_custom_nodes() or [])
            install_workflows(update_default=False)
        dl = Downloads(PLAN["models"], PLAN.get("download_concurrency", 8))
        dl.start()
        dl.wait([m["id"] for m in PLAN["models"]])
        dl.sync_links()
        _verify_downloaded_models(PLAN["models"])
        if not is_h3_fetch and (newly_installed_nodes or PLAN.get("custom_nodes")):
            live_ready = up()
            proc_alive = False if live_ready else _comfy_proc_alive()
            if not live_ready and proc_alive:
                for _ in range(3):
                    time.sleep(1)
                    if up():
                        live_ready = True
                        break
            missing_before = (
                _workflows_missing_live_nodes(PLAN.get("workflows") or [], strict=True)
                if live_ready
                else (["<comfy_unresponsive>"] if proc_alive else [])
            )
            needs_restart = bool(newly_installed_nodes) or bool(missing_before)
            if needs_restart and (live_ready or proc_alive):
                busy_state = None
                for _ in range(15):
                    busy_state = _is_comfy_busy()
                    if busy_state is False:
                        break
                    time.sleep(2)
                if busy_state is True:
                    raise RuntimeError(
                        "新节点与模型已下载完成，但当前正在执行生成任务无法自动加载新插件；请待当前任务结束后点击重试以完成节点注册。"
                    )
                if busy_state is not False:
                    raise RuntimeError(
                        "新节点与模型已下载完成，但当前 ComfyUI 队列状态无响应，暂未强行重启以免中断在途任务；请稍后点击重试。"
                    )
                target_nodes = newly_installed_nodes or [n["id"] for n in (PLAN.get("custom_nodes") or [])]
                print(f"  restarting ComfyUI to register custom nodes: {target_nodes}", flush=True)
                with open(SWITCH_LOCK_FILE, "w", encoding="utf-8") as lock_f:
                    lock_f.write(str(time.time()))
                try:
                    _stop_comfyui_for_switch()
                    _launch_comfy_background(append_log=True)
                    for _ in range(120):
                        if up():
                            break
                        time.sleep(1)
                    else:
                        raise RuntimeError("ComfyUI did not come back up after loading new custom nodes")
                    missing_after = _workflows_missing_live_nodes(PLAN.get("workflows") or [], strict=True)
                    if missing_after:
                        raise RuntimeError(
                            "ComfyUI restarted but required node class(es) failed to register: "
                            + ", ".join(missing_after[:5])
                        )
                finally:
                    try:
                        os.unlink(SWITCH_LOCK_FILE)
                    except OSError:
                        pass
    except Exception as e:  # noqa: BLE001
        if dl is not None and hasattr(dl, "stop"):
            dl.stop()
        print(f"KIT_FETCH_FAILED {json.dumps({'workflows': ids, 'error': repr(e)[:300]})}", flush=True)
        return
    print(f"KIT_FETCHED {json.dumps({'workflows': ids})}", flush=True)


def _stop_comfyui_for_switch():
    """Stop the running ComfyUI process in-place while keeping cloudflared tunnel and watchdog alive."""
    sh("pkill -f 'main.py --listen' || true", check=False, quiet=True)
    for _ in range(30):
        if not up():
            return
        time.sleep(0.5)
    sh("pkill -9 -f 'main.py --listen' || true", check=False, quiet=True)
    for _ in range(10):
        if not up():
            return
        time.sleep(0.5)


def _prune_unused_models(keep_dests, extra_roots=None, preserve_staging_ids=None):
    """Remove cached model weights not needed by the target profile so Colab disk/RAM does not fill up."""
    keep_norm = {d.lstrip("/") for d in keep_dests}
    candidates = []
    for r in (extra_roots or ()):
        if r and os.path.isdir(r):
            candidates.append(r)
    if STORE_ROOT and os.path.isdir(f"{STORE_ROOT}/models"):
        candidates.append(f"{STORE_ROOT}/models")
    if os.path.isdir(f"{RAM_STORE_DIR}/models"):
        candidates.append(f"{RAM_STORE_DIR}/models")
    comfy_models = f"{COMFY}/models"
    if os.path.isdir(comfy_models):
        candidates.append(comfy_models)
    roots = []
    seen_real = set()
    for r in candidates:
        rp = os.path.realpath(r)
        if rp not in seen_real:
            seen_real.add(rp)
            roots.append(r)
    removed_bytes = 0
    for root in roots:
        for dirpath, _, filenames in os.walk(root):
            for fname in filenames:
                if fname.startswith("put_") or fname in (".gitkeep", "README.md", ".DS_Store"):
                    continue
                fpath = os.path.join(dirpath, fname)
                rel = os.path.relpath(fpath, root).replace("\\", "/")
                if rel in keep_norm:
                    continue
                try:
                    if os.path.islink(fpath):
                        os.unlink(fpath)
                    else:
                        sz = os.path.getsize(fpath)
                        if sz < (1 << 20):
                            continue
                        removed_bytes += sz
                        os.unlink(fpath)
                except OSError:
                    pass
    if removed_bytes > 0:
        print(f"  pruned {removed_bytes / 1e9:.2f} GB of unused model weights before switch", flush=True)
    if not extra_roots:
        for hf_dir in (f"{RAM_STORE_DIR}/hf", DISK_HF_TMP):
            _purge_hf_staging_dir(hf_dir, keep_entries=preserve_staging_ids)


def _verify_downloaded_models(models):
    """Verify every required model file exists at its final ComfyUI path and is non-empty."""
    missing = []
    for m in models:
        dst = f"{COMFY}/models/{m['dest']}"
        try:
            if not os.path.isfile(dst) or os.path.getsize(dst) <= 0:
                missing.append(m["dest"])
        except OSError:
            missing.append(m["dest"])
    if missing:
        raise RuntimeError("missing or empty model file(s) after download: " + ", ".join(missing))


def _switch_model_dests():
    # Keep an already downloaded matching image/video enhancer without scheduling a download.
    keep = {m["dest"] for m in PLAN.get("models") or []}
    if PLAN.get("h3_enhancer"):
        keep.add(PLAN["h3_enhancer"]["dest"])
    return keep


def _h3_enhancer_status():
    if not PLAN.get("h3_enhancer"):
        return {}
    path = f"{COMFY}/models/{PLAN['h3_enhancer']['dest']}"
    try:
        ready = os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        # Optional enhancement must not prevent a normal wake.
        ready = False
    return {"h3_enhancer_ready": ready}


def _workflows_missing_live_nodes(workflows, *, strict=False):
    """Return active node class names from installed workflow JSONs that are absent from live `/object_info`."""
    if not workflows:
        return []
    registry = None
    attempts = 3 if strict else 1
    for i in range(attempts):
        try:
            parsed = json.loads(fetch(f"http://127.0.0.1:{PORT}/object_info", timeout=10))
            if isinstance(parsed, dict) and parsed:
                registry = parsed
                break
        except (OSError, ValueError):
            pass
        if i + 1 < attempts:
            time.sleep(1)
    if not isinstance(registry, dict) or not registry:
        return ["<object_info_unavailable>"] if strict else []
    wf_dir = f"{COMFY}/user/default/workflows"
    missing = []
    for wf in workflows:
        wf_path = os.path.join(wf_dir, f"{wf['id']}.json")
        try:
            with open(wf_path, "r", encoding="utf-8") as f:
                g = json.load(f)
        except (OSError, ValueError):
            continue
        if not isinstance(g, dict):
            continue
        subs = {s["id"]: s for s in ((g.get("definitions") or {}).get("subgraphs") or []) if isinstance(s, dict) and s.get("id")}
        seen = set()
        pending = [g]
        while pending:
            cur = pending.pop()
            for node in (cur.get("nodes") or []):
                if not isinstance(node, dict):
                    continue
                kind = node.get("type")
                if not kind or node.get("mode") in (2, 4) or kind in ("Note", "MarkdownNote", "Reroute", "PrimitiveNode"):
                    continue
                if kind in subs:
                    if kind not in seen:
                        seen.add(kind)
                        pending.append(subs[kind])
                elif kind not in registry and kind not in missing:
                    missing.append(str(kind))
    return missing


def _read_installed_kit_json():
    try:
        with open(f"{COMFY}/user/default/kit.json", "r", encoding="utf-8") as f:
            kit = json.load(f)
        return kit if isinstance(kit, dict) else None
    except (OSError, ValueError):
        return None


def _is_same_profile_retry(plan=None):
    p = plan if isinstance(plan, dict) else PLAN
    target_profile = str(p.get("profile") or "").strip()
    if not target_profile:
        return False
    kit = _read_installed_kit_json()
    if kit is None:
        return False
    installed_profile = str(kit.get("profile") or "").strip()
    if installed_profile:
        return installed_profile == target_profile
    # Tradeoff: Pre-upgrade VMs wrote `kit.json` without `"profile"`. Matching `default_workflow` and
    # workflow subset preserves in-progress `/content/hf/<model_id>` `.chunks` on same-preset retries
    # (built-in variants that swap weights assign distinct `model.id` suffixes so chunk IDs never collide).
    planned_wfs = list(p.get("workflows") or [])
    expected_default = next((f"{w['id']}.json" for w in planned_wfs if w.get("default")), None)
    installed_ids = {str(w.get("id") or "") for w in (kit.get("workflows") or []) if isinstance(w, dict)}
    planned_ids = {str(w["id"]) for w in planned_wfs}
    return bool(planned_ids) and kit.get("default_workflow") == expected_default and planned_ids.issubset(installed_ids)


def _running_vm_matches_plan(plan=None, *, check_live=False):
    """Return True only when the live ComfyUI on this VM already matches the target profile
    and has all planned workflow JSONs, custom nodes, LoRAs, and required startup model weights on disk."""
    p = plan if isinstance(plan, dict) else PLAN
    kit = _read_installed_kit_json()
    if kit is None:
        return False
    target_profile = str(p.get("profile") or "").strip()
    installed_profile = str(kit.get("profile") or "").strip()
    planned_wfs = list(p.get("workflows") or [])
    if target_profile and installed_profile and installed_profile != target_profile:
        return False
    expected_default = next((f"{w['id']}.json" for w in planned_wfs if w.get("default")), None)
    installed_ids = {str(w.get("id") or "") for w in (kit.get("workflows") or []) if isinstance(w, dict)}
    planned_ids = {str(w["id"]) for w in planned_wfs}
    if target_profile or planned_wfs:
        if kit.get("default_workflow") != expected_default or not planned_ids.issubset(installed_ids):
            return False
        if not planned_ids and installed_ids:
            return False
    for n in (p.get("custom_nodes") or []):
        nid = str((n or {}).get("id") or "").strip()
        if nid and not os.path.isdir(f"{COMFY}/custom_nodes/{nid}"):
            return False
    if p.get("h3_video_adapter") or p.get("h3_image_adapter"):
        if not os.path.isfile(f"{COMFY}/custom_nodes/kit_h3/__init__.py"):
            return False
        if p.get("h3_image_adapter"):
            try:
                with open(f"{COMFY}/custom_nodes/kit_h3/h3_nodes.py", "r", encoding="utf-8") as h3_f:
                    h3_src = h3_f.read()
            except OSError:
                return False
            if "image_5" not in h3_src:
                return False
    wf_dir = f"{COMFY}/user/default/workflows"
    for w in planned_wfs:
        wf_file = os.path.join(wf_dir, f"{w['id']}.json")
        try:
            if not os.path.isfile(wf_file) or os.path.getsize(wf_file) <= 0:
                return False
        except OSError:
            return False
        for u in (w.get("loras") or []):
            lora_dst = f"{COMFY}/models/loras/{u.rsplit('/', 1)[1]}"
            try:
                if not os.path.isfile(lora_dst) or os.path.getsize(lora_dst) <= 0:
                    return False
            except OSError:
                return False
    models = list(p.get("models") or [])
    required_models = [m for m in models if m.get("core")] if p.get("fast_start", True) else models
    for m in required_models:
        dst = f"{COMFY}/models/{m['dest']}"
        try:
            if not os.path.isfile(dst) or os.path.getsize(dst) <= 0:
                return False
        except OSError:
            return False
    if check_live:
        if p.get("custom_nodes") and _workflows_missing_live_nodes(planned_wfs, strict=True):
            return False
        if p.get("h3_video_adapter") or p.get("h3_image_adapter"):
            vids = {w["id"] for w in planned_wfs if _uses_h3_video_adapter(w)}
            eds = {w["id"] for w in planned_wfs if _uses_h3_edit_adapter(w)}
            if vids or eds:
                try:
                    _check_running_h3_nodes(vids, eds)
                except Exception:  # noqa: BLE001
                    return False
    return True


def main():
    dl_holder = [None]
    try:
        return _main_body(dl_holder)
    except BaseException:
        if dl_holder[0] is not None and hasattr(dl_holder[0], "stop"):
            dl_holder[0].stop()
        raise


def _main_body(dl_holder):
    os.makedirs(LOG, exist_ok=True)
    if PLAN.get("fetch_only"):
        return fetch_only()
    cfg = PLAN["comfyui"]
    was_explicit_switch = bool(PLAN.get("in_place_switch"))
    is_switch = was_explicit_switch
    same_profile_retry = _is_same_profile_retry(PLAN)
    if not is_switch:
        live_up = up()
        if not live_up and _comfy_proc_alive():
            for _ in range(3):
                time.sleep(1)
                if up():
                    live_up = True
                    break
        if live_up:
            if _running_vm_matches_plan(PLAN, check_live=True):
                # Do not restart a live editor to install the resume hook. An older
                # process continues with native events until its next normal setup.
                print("ComfyUI already running on this VM; skipping setup.", flush=True)
                print("KIT_READY " + json.dumps({"reused": True}), flush=True)
                return
            print(
                f"ComfyUI running on this VM does not match target profile '{PLAN.get('profile')}' "
                "or is missing required workflow/model files; switching in place …",
                flush=True,
            )
            is_switch = True
        elif _comfy_proc_alive():
            print("Existing ComfyUI process found unresponsive on :8188; stopping before setup …", flush=True)
            is_switch = True
    ts("main_start")

    # Start model downloads immediately at T0 into RAM tmpfs to saturate the VM's ~7 Gbps network bandwidth.
    # Model downloads run concurrently with cloudflared installation, ComfyUI git clone, and pip dependencies.
    os.environ["HF_HUB_ENABLE_HF_TRANSFER"] = "1"
    os.environ["HF_HUB_DISABLE_XET"] = "1"
    os.environ["KIT_DL_CONNS"] = str(PLAN.get("download_connections", 8))
    if PLAN.get("xet_high_performance", True):
        os.environ["HF_XET_HIGH_PERFORMANCE"] = "1"  # only bites on the huggingface_hub fallback path
    os.environ["HF_HUB_DISABLE_PROGRESS_BARS"] = "1"  # tqdm bars flood the wake-page log

    with Stage("bootstrap"):
        try:
            os.unlink(LAST_CRASH_FILE)
        except FileNotFoundError:
            pass
        try:
            open(SWITCH_LOCK_FILE, "w").write(str(time.time()))
        except OSError:
            pass
        if is_switch:
            stop_watchdog()
            print(f"In-place profile switch -> {PLAN.get('profile')}: stopping current ComfyUI …", flush=True)
            _stop_comfyui_for_switch()
            keep_staging = (
                {m["id"] for m in (PLAN.get("models") or []) if m.get("id")}
                if (same_profile_retry and not was_explicit_switch)
                else None
            )
            _prune_unused_models(_switch_model_dests(), preserve_staging_ids=keep_staging)
            wf_dir = f"{COMFY}/user/default/workflows"
            if os.path.isdir(wf_dir):
                for wf_f in os.listdir(wf_dir):
                    if wf_f.endswith(".json"):
                        try:
                            os.unlink(os.path.join(wf_dir, wf_f))
                        except OSError:
                            pass
        if not os.path.isdir(f"{COMFY}/.git"):
            if os.path.exists(COMFY):
                shutil.rmtree(COMFY)
            sh(f"git clone -q {cfg['repo']} {COMFY} && cd {COMFY} && git checkout -q {cfg['commit']}")
        else:
            sh(f"cd {COMFY} && (git checkout -q {cfg['commit']} || (git fetch -q origin && git checkout -q {cfg['commit']}))")

        store = setup_model_store(PLAN)
        if store:
            point_models_to(store)
        dl = Downloads(PLAN["models"], PLAN.get("download_concurrency", 8))
        dl_holder[0] = dl
        dl.start()  # downloads run in parallel from here with everything below
        ts("downloads_started")

        # uv is only needed by the deps stage -> install it in the background while cloudflared
        # installs and models download.
        pip_uv = subprocess.Popen([sys.executable, "-m", "pip", "install", "-q", "-U", "uv"],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        procs = []
        if not shutil.which("cloudflared"):
            procs.append(subprocess.Popen(
                "wget -q -O /tmp/cf.deb https://github.com/cloudflare/cloudflared/releases/latest/download/"
                "cloudflared-linux-amd64.deb && dpkg -i /tmp/cf.deb >/dev/null", shell=True))
        for p in procs:
            if p.wait() != 0:
                raise RuntimeError("bootstrap step failed")
        dl.sync_links()
        if not is_switch:
            try:
                os.unlink("/content/.max_session_s")
            except FileNotFoundError:
                pass
            if PLAN.get("defer_tunnel"):
                try:
                    os.unlink("/content/.tunnel_enabled")
                except FileNotFoundError:
                    pass
        if not is_switch or os.system("pgrep -f 'cloudflared tunnel' > /dev/null") != 0:
            start_tunnel()  # cloudflared retries until :8188 answers, so start it early
        sh("nvidia-smi --query-gpu=name,memory.total --format=csv,noheader", check=False)
        pip_uv.wait()  # uv must be on PATH before the deps stage uses it

    with Stage("deps"):
        frontend = cfg.get("frontend_package")
        filter_rx = '^(torch|torchvision|torchaudio' + ('|comfyui[-_]frontend[-_]package' if frontend else '') + ')([<>=~ ]|$)'
        sh(f"cd {COMFY} && grep -viE {repr(filter_rx)} requirements.txt > /tmp/req.txt && "
           + (f"(uv pip install --system -q -r /tmp/req.txt {repr(frontend) if frontend else ''} || "
              if PLAN.get("pip_installer", "uv") == "uv" else "(")
           + f"pip install -q -r /tmp/req.txt {repr(frontend) if frontend else ''})")
        install_custom_nodes()
        dl.sync_links()

    with Stage("install_workflows"):
        install_workflows()
        apply_settings()
        dl.sync_links()
    # ComfyUI is started BEFORE the last models land, so its ~30 s of startup (torch import,
    # custom nodes) overlaps the tail of the download instead of sitting on the critical path.
    # Safe because ComfyUI's filename cache is invalidated by folder mtime (folder_paths.py
    # cached_filename_list_), so the model list refreshes as soon as the files appear.
    for d in ("audio_encoders", "checkpoints", "clip", "clip_vision", "configs", "controlnet", "diffusers",
              "diffusion_models", "embeddings", "gligen", "hypernetworks", "latent_upscale_models",
              "longcat", "loras", "model_patches", "scene_models", "style_models", "text_encoders", "unet",
              "upscale_models", "vae", "vocoders"):
        os.makedirs(f"{COMFY}/models/{d}", exist_ok=True)
    ts("comfy_starting")
    # the boot runs in parallel with the remaining downloads -> tell the gate so the wake page
    # can show it as a concurrent step instead of a serial one
    print("KIT_PARALLEL booting start", flush=True)
    t_comfy = time.time()
    _launch_comfy_background(append_log=False)
    ts("download_wait")
    with Stage("download"):
        required_models = [m for m in PLAN["models"] if m.get("core")] if PLAN.get("fast_start", True) else list(PLAN["models"])
        dl.wait([m["id"] for m in required_models])
        dl.sync_links()
        _verify_downloaded_models(required_models)
    ts("comfy_check")
    with Stage("comfy_boot"):
        for _ in range(300):
            if up():
                break
            time.sleep(1)
        else:
            sh(f"tail -40 {LOG}/comfyui.log", check=False)
            raise RuntimeError("ComfyUI did not start")
        sh(f"grep -iE 'IMPORT FAILED|Traceback' {LOG}/comfyui.log | tail -10", check=False, quiet=True)
    try:
        os.unlink(SWITCH_LOCK_FILE)
    except FileNotFoundError:
        pass
    # report the real boot time (it ran in parallel with the download, not after it)
    TIMES["comfy_boot"] = round(time.time() - t_comfy, 1)
    print(f"KIT_PARALLEL booting done {TIMES['comfy_boot']}", flush=True)
    if PLAN.get("smoke"):
        with Stage("smoke"):
            smoke()
    ts("ready")
    if not spawn_watchdog(restart=is_switch):
        if not any(t.name == "kit_watchdog" for t in threading.enumerate()):
            threading.Thread(target=watchdog, name="kit_watchdog", daemon=True).start()
    print("KIT_READY " + json.dumps({"total_s": round(time.time() - T0), "stages": TIMES, **_h3_enhancer_status(),
                                     "background_downloads": len(PLAN["models"]) - dl.files_done,
                                     "keepalive": "gate-heartbeat"}), flush=True)
    # Return instead of looping forever: a cell that never finishes blocks the Jupyter kernel, and
    # every later `colab exec` (gate heartbeat, on-demand fetch) would queue behind it. The runtime
    # stays alive because the gate touches the kernel every ~90 s (Colab reclaims idle runtimes
    # after ~12 min), and the cost guard keeps running in its own process.


if __name__ == "__main__":
    if os.environ.get("KIT_WATCHDOG_ONLY") == "1":
        watchdog()
    elif os.environ.pop("KIT_ACTIVATE_TUNNEL_ONLY", None) == "1":
        try:
            start_tunnel(force_activate=True)
            print("KIT_TUNNEL_ACTIVE", flush=True)
        except KitAbort:
            pass
    else:
        try:
            main()
        except KitAbort:
            pass
        finally:
            try:
                os.unlink(SWITCH_LOCK_FILE)
            except FileNotFoundError:
                pass
