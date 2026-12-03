#!/usr/bin/env python3
"""
discover_stations.py - Resilient 3-Pass FM HD Radio Station Discovery & Quality Auditor

Sweeps the FM band using nrsc5 + RTL-SDR to discover HD Radio stations, verify
signal strength, codec quality (HE-AAC 44.1 kHz / bitrate / stereo), genre & ID3
metadata hygiene, and measure music yield and DJ intro/outro overlap.

Designed for unattended overnight runs:
  - Atomic JSON checkpointing after every probe (safe to Ctrl-C and --resume)
  - Automatic RTL-SDR USB error detection with backoff and retry
  - Records ALL discovered HD stations (preferred, neutral, and excluded) into
    discovery_data.json + discovery_report.md so genre/quality filters can be
    inspected and tuned against your actual local RF landscape
  - Emits a ranked candidate stations.discovered.conf (never overwrites stations.conf)

Typical usage:
  # Full 3-pass overnight discovery (uses scanner.conf.json in repo root):
  ./scripts/discover_stations.py --output-dir ./discovery

  # Run Pass 1 only first to quickly map your local FM band (~8-12 min):
  ./scripts/discover_stations.py --pass 1 --output-dir ./discovery

  # Resume an interrupted run:
  ./scripts/discover_stations.py --resume --output-dir ./discovery

  # Test the full 3-pass pipeline offline against support/sample.xz (decompressed):
  ./scripts/discover_stations.py --iq-file /path/to/sample --pass all --pass2-delay 0 --pass3-dwell-min 0.3 --output-dir /tmp/disc_test
"""

import argparse
import datetime
import json
import math
import os
import re
import selectors
import shutil
import signal
import statistics
import subprocess
import sys
import tempfile
import time

try:
    import numpy as np
    HAS_NUMPY = True
except ImportError:
    HAS_NUMPY = False


REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CONFIG_PATH = os.path.join(REPO_ROOT, "scanner.conf.json")

DEFAULT_CONFIG = {
    "band": {
        "freq_start_mhz": 88.1,
        "freq_end_mhz": 107.9,
        "freq_step_mhz": 0.2,
        "max_program": 1,
    },
    "filters": {
        "min_mer_db": 10.0,
        "min_bitrate_kbps": 28.0,
        "min_lock_rate_pct": 50.0,
        "require_stereo": True,
        "preferred_nrsc5_types": [
            "Classic Rock", "Rock", "Soft Rock", "Top 40",
            "Adult Hits", "College", "Oldies",
        ],
        "excluded_nrsc5_types": [
            "Country", "Foreign Language", "Spanish Talk", "Spanish Music",
            "News", "Information", "Sports", "Talk", "Religious Talk",
            "Weather", "Traffic", "Emergency", "Emergency Test",
            "Special Reading Services",
        ],
        "preferred_keywords": [
            "classic rock", "rock", "pop", "alternative", "alt ",
            "indie", "hits", "modern", "new wave", "90s", "80s", "70s",
        ],
        "excluded_keywords": [
            "country", "western", "spanish", "espanol", "español", "latino",
            "latina", "regional mexican", "tejano", "ranchera", "banda",
            "norteno", "reggaeton", "chinese", "mandarin", "cantonese",
            "punjabi", "hindi", "korean", "vietnamese", "sports", "news",
            "talk", "espn", "fox sports", "npr", "ministry", "christian talk",
        ],
        "id3_spam_patterns": [
            "http://", "https://", ".com", ".org", ".fm", "1-800", "1-888",
            "call 1-", "call now", "call us", "text us", "text to ",
            "listen live", "download the app", "get the app", "iheartradio",
            "commercial",
        ],
    },
    "passes": {
        "cycles": 3,
        "cycle_delay_min": 15.0,
        "usb_settle_sec": 0.6,
        "usb_retry_max": 3,
        "usb_retry_backoff_sec": 15.0,
        "pass1_sync_timeout_sec": 7.0,
        "pass1_dwell_sec": 15.0,
        "pass1_subprogram_dwell_sec": 12.0,
        "pass2_delay_min": 10.0,
        "pass2_rounds": 1,
        "pass2_dwell_sec": 16.0,
        "pass3_top_n": 6,
        "pass3_dwell_min": 20.0,
        "pass3_min_song_sec": 90.0,
        "pass3_keep_audio": False,
    },
}

# Compiled regexes matching nrsc5 src/main.c stderr logs (anchored to optional HH:MM:SS prefix)
_TS = r"^(?:\d{2}:\d{2}:\d{2}\s+)?"
RE_MER = re.compile(_TS + r"MER:\s*(-?\d+(?:\.\d+)?)\s*dB\s*\(lower\),\s*(-?\d+(?:\.\d+)?)\s*dB\s*\(upper\)")
RE_BER = re.compile(_TS + r"BER:\s*(\d+(?:\.\d+)?)")
RE_STATION_NAME = re.compile(_TS + r"Station name:\s*(.+?)\s*$")
RE_SLOGAN = re.compile(_TS + r"Slogan:\s*(.+?)\s*$")
RE_STATION_ID = re.compile(_TS + r"Country:\s*(\S+),\s*FCC facility ID:\s*(\d+)")
RE_AUDIO_SERVICE = re.compile(
    _TS + r"Audio service\s+(\d+):\s+(\w+),\s+type:\s+([^,]+),\s+codec:\s+(\d+),\s+blend:\s+(\d+),\s+gain:\s+(-?\d+)\s*dB"
)
RE_AUDIO_PROGRAM = re.compile(
    _TS + r"Audio program\s+(\d+):\s+(\w+),\s+type:\s+([^,]+),\s+sound experience\s+(\d+)"
)
RE_BITRATE = re.compile(_TS + r"Audio bit rate:\s*(\d+(?:\.\d+)?)\s*kbps")
RE_CRC_MISMATCH = re.compile(_TS + r"Audio packet CRC mismatches:\s*(\d+)")
RE_TITLE = re.compile(_TS + r"Title:\s*(.*)$")
RE_ARTIST = re.compile(_TS + r"Artist:\s*(.*)$")
RE_ALBUM = re.compile(_TS + r"Album:\s*(.*)$")
RE_GENRE = re.compile(_TS + r"Genre:\s*(.*)$")
RE_COMMERCIAL = re.compile(_TS + r"Commercial:\s*(.*)$")
RE_HDC2AAC_SUMMARY = re.compile(
    r"(\d+)\s+frames converted,\s+(\d+)\s+corrupt/skipped,\s+(\d+)\s+SBR preserved,\s+(\d+)\s+SBR dropped"
)
RE_SILENCE_START = re.compile(r"silence_start:\s*(-?\d+(?:\.\d+)?)")
RE_SILENCE_END = re.compile(r"silence_end:\s*(-?\d+(?:\.\d+)?)")

USB_ERROR_NEEDLES = (
    "failed to open",
    "open device failed",
    "set frequency failed",
    "nrsc5_open error",
    "rtlsdr_reset_buffer failed",
    "lost device",
    "no supported devices",
    "usb_claim_interface",
    "could not open",
    "unable to open",
    "rtlsdr_open",
    "device or resource busy",
)

STOP_REQUESTED = False


def _handle_stop_signal(signum, _frame):
    global STOP_REQUESTED
    STOP_REQUESTED = True


def utc_now_iso():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def local_now_str():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def deep_merge(base, override):
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config(config_path):
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if config_path and os.path.isfile(config_path):
        with open(config_path, "r", encoding="utf-8") as f:
            user_cfg = json.load(f)
        cfg = deep_merge(cfg, user_cfg)
    return cfg


def find_binary(explicit_path, repo_rel_path, fallback_name):
    if explicit_path:
        if os.path.isfile(explicit_path) and os.access(explicit_path, os.X_OK):
            return explicit_path
        return None
    candidate = os.path.join(REPO_ROOT, repo_rel_path)
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate
    return shutil.which(fallback_name)


def station_key(freq_mhz, program):
    return f"{freq_mhz:.1f}_HD{program + 1}"


class Logger:
    def __init__(self, log_path):
        self.log_path = log_path
        os.makedirs(os.path.dirname(log_path), exist_ok=True)

    def log(self, msg):
        line = f"[{local_now_str()}] {msg}"
        print(line, flush=True)
        try:
            with open(self.log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass


def atomic_write_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2, sort_keys=False)
        f.write("\n")
    os.replace(tmp_path, path)


def atomic_write_text(path, text):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp_path = path + ".tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp_path, path)


def terminate_process_group(proc, sig=signal.SIGTERM, wait_sec=3.0, signal_group=True):
    if proc.poll() is not None:
        return
    try:
        if signal_group:
            os.killpg(os.getpgid(proc.pid), sig)
        else:
            proc.send_signal(sig)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=wait_sec)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except OSError:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            pass


# ---------------------------------------------------------------------- #
# Audio / HDC inspection helpers                                         #
# ---------------------------------------------------------------------- #

def inspect_hdc_dump(hdc_path, hdc2aac_bin):
    """
    Runs hdc2aac + ffprobe on a captured HDC snippet to measure actual
    audio profile (HE-AAC vs AAC-LC), sample rate, channels, and SBR ratio.
    """
    info = {
        "hdc_bytes": 0,
        "frames_converted": 0,
        "frames_corrupt": 0,
        "sbr_preserved": 0,
        "sbr_dropped": 0,
        "audio_profile": "",
        "sample_rate": 0,
        "channels": 0,
    }
    if not hdc_path or not os.path.isfile(hdc_path):
        return info
    try:
        info["hdc_bytes"] = os.path.getsize(hdc_path)
    except OSError:
        return info
    if info["hdc_bytes"] < 256 or not hdc2aac_bin:
        return info

    aac_path = hdc_path + ".aac"
    try:
        res = subprocess.run(
            [hdc2aac_bin, hdc_path, aac_path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
        )
        m = RE_HDC2AAC_SUMMARY.search(res.stderr)
        if m:
            info["frames_converted"] = int(m.group(1))
            info["frames_corrupt"] = int(m.group(2))
            info["sbr_preserved"] = int(m.group(3))
            info["sbr_dropped"] = int(m.group(4))

        if os.path.isfile(aac_path) and os.path.getsize(aac_path) > 128 and shutil.which("ffprobe"):
            p = subprocess.run(
                [
                    "ffprobe", "-v", "error",
                    "-select_streams", "a:0",
                    "-show_entries", "stream=profile,sample_rate,channels",
                    "-of", "default=noprint_wrappers=1",
                    aac_path,
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
            )
            if p.returncode == 0:
                for line in p.stdout.splitlines():
                    if "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    k, v = k.strip(), v.strip()
                    if k == "profile":
                        info["audio_profile"] = v
                    elif k == "sample_rate":
                        try:
                            info["sample_rate"] = int(v)
                        except ValueError:
                            pass
                    elif k == "channels":
                        try:
                            info["channels"] = int(v)
                        except ValueError:
                            pass
    except (subprocess.TimeoutExpired, OSError):
        pass
    finally:
        if os.path.isfile(aac_path):
            try:
                os.unlink(aac_path)
            except OSError:
                pass
    return info


def probe_m4a_quality(m4a_path):
    info = {"profile": "", "sample_rate": 0, "channels": 0, "bit_rate": 0, "duration": 0.0}
    if not os.path.isfile(m4a_path) or not shutil.which("ffprobe"):
        return info
    try:
        p = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-select_streams", "a:0",
                "-show_entries", "stream=profile,sample_rate,channels,bit_rate:format=duration",
                "-of", "default=noprint_wrappers=1",
                m4a_path,
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
        )
        if p.returncode == 0:
            for line in p.stdout.splitlines():
                if "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k, v = k.strip(), v.strip()
                if k == "profile":
                    info["profile"] = v
                elif k in ("sample_rate", "channels", "bit_rate"):
                    try:
                        info[k] = int(v)
                    except ValueError:
                        pass
                elif k == "duration":
                    try:
                        info["duration"] = float(v)
                    except ValueError:
                        pass
    except (subprocess.TimeoutExpired, OSError):
        pass
    return info


# ---------------------------------------------------------------------- #
# nrsc5 live / offline probing                                           #
# ---------------------------------------------------------------------- #

def build_nrsc5_cmd(nrsc5_bin, freq_mhz, program, extra_args=None,
                    device_index=None, gain=None, ppm=None, iq_file=None):
    cmd = [nrsc5_bin]
    if iq_file:
        cmd.extend(["-r", iq_file])
    else:
        if device_index is not None:
            cmd.extend(["-d", str(device_index)])
        if gain is not None:
            cmd.extend(["-g", str(gain)])
        if ppm is not None:
            cmd.extend(["-p", str(ppm)])
    if extra_args:
        cmd.extend(extra_args)
    if not iq_file:
        cmd.append(f"{freq_mhz:.1f}")
    cmd.append(str(program))
    return cmd


def run_nrsc5_probe(
    nrsc5_bin,
    hdc2aac_bin,
    freq_mhz,
    program,
    sync_timeout_sec,
    dwell_sec,
    dump_hdc=True,
    early_stop_ready=False,
    wait_for_subprograms=False,
    record_dir=None,
    min_song_sec=None,
    device_index=None,
    gain=None,
    ppm=None,
    iq_file=None,
    usb_settle_sec=0.6,
    usb_retry_max=3,
    usb_retry_backoff_sec=15.0,
    logger=None,
):
    """
    Runs nrsc5 on (freq_mhz, program) and parses all SIS/SIG/MER/BER/bitrate/ID3
    events in real time. Retries automatically on transient RTL-SDR USB errors.
    """
    attempt = 0
    while True:
        attempt += 1
        result = _run_nrsc5_once(
            nrsc5_bin=nrsc5_bin,
            hdc2aac_bin=hdc2aac_bin,
            freq_mhz=freq_mhz,
            program=program,
            sync_timeout_sec=sync_timeout_sec,
            dwell_sec=dwell_sec,
            dump_hdc=dump_hdc,
            early_stop_ready=early_stop_ready,
            wait_for_subprograms=wait_for_subprograms,
            record_dir=record_dir,
            min_song_sec=min_song_sec,
            device_index=device_index,
            gain=gain,
            ppm=ppm,
            iq_file=iq_file,
        )
        if not iq_file and usb_settle_sec > 0:
            time.sleep(usb_settle_sec)

        if result["usb_error"] and not iq_file and attempt <= usb_retry_max and not STOP_REQUESTED:
            backoff = usb_retry_backoff_sec * attempt
            if logger:
                logger.log(
                    f"  [USB WARN] RTL-SDR error on {freq_mhz:.1f} HD{program+1} "
                    f"({result['usb_error_msg']}); retrying in {backoff:.0f}s "
                    f"(attempt {attempt}/{usb_retry_max})"
                )
            _interruptible_sleep(backoff)
            continue
        return result


def _interruptible_sleep(seconds):
    deadline = time.monotonic() + max(0.0, seconds)
    while not STOP_REQUESTED and time.monotonic() < deadline:
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))


def _run_nrsc5_once(
    nrsc5_bin,
    hdc2aac_bin,
    freq_mhz,
    program,
    sync_timeout_sec,
    dwell_sec,
    dump_hdc,
    early_stop_ready,
    wait_for_subprograms,
    record_dir,
    min_song_sec,
    device_index,
    gain,
    ppm,
    iq_file,
):
    tmp_hdc_path = None
    extra_args = []
    if record_dir:
        os.makedirs(record_dir, exist_ok=True)
        extra_args.extend([
            "--record-songs", record_dir,
            "--preroll", "15",
            "--postroll", "15",
        ])
        # On offline short IQ test clips, record the initial track so Pass 3 can be exercised.
        # On live radio, skip mid-song initial tracks so intro/DJ metrics reflect real song starts.
        if iq_file:
            extra_args.append("--record-initial")
    else:
        # Discard PCM audio via libao raw driver so headless Pis never fail or play speaker audio
        extra_args.extend(["-o", "/dev/null", "-t", "raw"])
        if dump_hdc:
            fd, tmp_hdc_path = tempfile.mkstemp(prefix="nrsc5_disc_", suffix=".hdc")
            os.close(fd)
            extra_args.extend(["--dump-hdc", tmp_hdc_path])

    cmd = build_nrsc5_cmd(
        nrsc5_bin, freq_mhz, program, extra_args=extra_args,
        device_index=device_index, gain=gain, ppm=ppm, iq_file=iq_file,
    )

    env = os.environ.copy()
    if record_dir and min_song_sec is not None:
        min_packets = max(1, int(round(min_song_sec * 21.533)))
        env["NRSC5_RECORDER_MIN_PACKETS"] = str(min_packets)

    res = {
        "timestamp": utc_now_iso(),
        "freq_mhz": round(freq_mhz, 1),
        "program": program,
        "synced": False,
        "sync_count": 0,
        "sync_losses": 0,
        "elapsed_sec": 0.0,
        "station_name": "",
        "slogan": "",
        "country": "",
        "fcc_facility_id": None,
        "mer_lower_samples": [],
        "mer_upper_samples": [],
        "ber_samples": [],
        "bitrate_samples": [],
        "crc_mismatches": 0,
        "commercial_events": 0,
        "services": {},
        "id3_snapshots": [],
        "hdc_info": {},
        "usb_error": False,
        "usb_error_msg": "",
    }

    current_id3 = {"title": "", "artist": "", "album": "", "genre": ""}
    last_recorded_id3 = None
    last_nonempty_line = ""

    def flush_id3_snapshot():
        nonlocal last_recorded_id3
        if not (current_id3["title"] or current_id3["artist"]):
            return
        sig = (current_id3["title"], current_id3["artist"], current_id3["album"], current_id3["genre"])
        if sig != last_recorded_id3:
            res["id3_snapshots"].append({
                "time": utc_now_iso(),
                "title": current_id3["title"],
                "artist": current_id3["artist"],
                "album": current_id3["album"],
                "genre": current_id3["genre"],
            })
            last_recorded_id3 = sig

    t_start = time.monotonic()
    t_first_sync = None
    proc = None
    sel = selectors.DefaultSelector()

    def process_line(raw_line):
        nonlocal t_first_sync, last_nonempty_line, current_id3
        line = raw_line.strip()
        if not line:
            return False
        last_nonempty_line = line
        low = line.lower()
        if any(needle in low for needle in USB_ERROR_NEEDLES):
            res["usb_error"] = True
            res["usb_error_msg"] = line
            return True

        if "Synchronized" in line:
            res["synced"] = True
            res["sync_count"] += 1
            if t_first_sync is None:
                t_first_sync = time.monotonic()
            return False
        if "Lost synchronization" in line:
            res["sync_losses"] += 1
            return False

        m = RE_MER.search(line)
        if m:
            res["mer_lower_samples"].append(float(m.group(1)))
            res["mer_upper_samples"].append(float(m.group(2)))
            return False

        m = RE_BER.search(line)
        if m:
            res["ber_samples"].append(float(m.group(1)))
            return False

        m = RE_STATION_NAME.search(line)
        if m:
            res["station_name"] = m.group(1).strip()
            return False

        m = RE_SLOGAN.search(line)
        if m:
            res["slogan"] = m.group(1).strip()
            return False

        m = RE_STATION_ID.search(line)
        if m:
            res["country"] = m.group(1).strip()
            res["fcc_facility_id"] = int(m.group(2))
            return False

        m = RE_AUDIO_SERVICE.search(line)
        if m:
            pnum = int(m.group(1))
            svc = res["services"].setdefault(str(pnum), {"program": pnum})
            svc["access"] = m.group(2)
            svc["nrsc5_type"] = m.group(3).strip()
            svc["codec"] = int(m.group(4))
            svc["gain_db"] = int(m.group(6))
            return False

        m = RE_AUDIO_PROGRAM.search(line)
        if m:
            pnum = int(m.group(1))
            svc = res["services"].setdefault(str(pnum), {"program": pnum})
            svc["access"] = m.group(2)
            if not svc.get("nrsc5_type") or svc["nrsc5_type"] == "None":
                svc["nrsc5_type"] = m.group(3).strip()
            return False

        m = RE_BITRATE.search(line)
        if m:
            res["bitrate_samples"].append(float(m.group(1)))
            return False

        m = RE_CRC_MISMATCH.search(line)
        if m:
            res["crc_mismatches"] += int(m.group(1))
            return False

        m = RE_COMMERCIAL.search(line)
        if m:
            res["commercial_events"] += 1
            return False

        m = RE_TITLE.search(line)
        if m:
            new_title = m.group(1).strip()
            if current_id3["title"] or current_id3["artist"]:
                flush_id3_snapshot()
            current_id3 = {"title": new_title, "artist": "", "album": "", "genre": ""}
            return False

        m = RE_ARTIST.search(line)
        if m:
            current_id3["artist"] = m.group(1).strip()
            return False

        m = RE_ALBUM.search(line)
        if m:
            current_id3["album"] = m.group(1).strip()
            return False

        m = RE_GENRE.search(line)
        if m:
            current_id3["genre"] = m.group(1).strip()
            return False

        return False

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            start_new_session=True,
            env=env,
        )
        stderr_fd = proc.stderr.fileno()
        os.set_blocking(stderr_fd, False)
        sel.register(stderr_fd, selectors.EVENT_READ)

        raw_buf = bytearray()
        eof = False

        while True:
            now = time.monotonic()
            elapsed = now - t_start

            if STOP_REQUESTED:
                break
            if not iq_file:
                if not res["synced"] and elapsed >= sync_timeout_sec:
                    break
                if elapsed >= dwell_sec:
                    break
                if early_stop_ready and res["synced"] and t_first_sync is not None:
                    lock_age = now - t_first_sync
                    min_lock_age = 6.0 if (not wait_for_subprograms or len(res["services"]) > 1) else 9.0
                    hdc_sz = os.path.getsize(tmp_hdc_path) if (tmp_hdc_path and os.path.isfile(tmp_hdc_path)) else 0
                    if (
                        lock_age >= min_lock_age
                        and res["station_name"]
                        and res["mer_lower_samples"]
                        and res["bitrate_samples"]
                        and res["services"]
                        and (not dump_hdc or hdc_sz >= 2048)
                    ):
                        break
            else:
                if elapsed >= max(dwell_sec, 30.0):
                    break

            events = sel.select(timeout=0.25)
            if not events:
                if proc.poll() is not None:
                    break
                continue

            stop_usb = False
            while True:
                try:
                    chunk = os.read(stderr_fd, 4096)
                except BlockingIOError:
                    break
                except OSError:
                    eof = True
                    break
                if not chunk:
                    eof = True
                    break
                raw_buf.extend(chunk)
                while True:
                    nl = raw_buf.find(b"\n")
                    if nl < 0:
                        break
                    line_bytes = bytes(raw_buf[:nl])
                    del raw_buf[:nl + 1]
                    if process_line(line_bytes.decode("utf-8", errors="replace")):
                        stop_usb = True
                        break
                if stop_usb:
                    break

            if stop_usb:
                break
            if eof:
                if raw_buf:
                    process_line(raw_buf.decode("utf-8", errors="replace"))
                    raw_buf.clear()
                break

        if not iq_file and not STOP_REQUESTED and not res["usb_error"] and not res["synced"]:
            rc = proc.poll()
            if rc is not None and rc != 0:
                res["usb_error"] = True
                res["usb_error_msg"] = last_nonempty_line or f"nrsc5 exited early with status {rc}"
    finally:
        sel.close()
        if proc is not None:
            if record_dir:
                # Signal nrsc5 directly (not killpg) so recorder_destroy finishes post-roll
                # and joins background ffmpeg remux workers cleanly before SIGKILL fallback.
                terminate_process_group(proc, sig=signal.SIGTERM, wait_sec=15.0, signal_group=False)
            else:
                terminate_process_group(proc, sig=signal.SIGTERM, wait_sec=3.0, signal_group=True)
            if proc.stderr:
                try:
                    proc.stderr.close()
                except OSError:
                    pass

    flush_id3_snapshot()
    res["elapsed_sec"] = round(time.monotonic() - t_start, 2)

    if tmp_hdc_path:
        res["hdc_info"] = inspect_hdc_dump(tmp_hdc_path, hdc2aac_bin)
        try:
            os.unlink(tmp_hdc_path)
        except OSError:
            pass

    return res


# ---------------------------------------------------------------------- #
# Filtering, ID3 hygiene, and scoring                                    #
# ---------------------------------------------------------------------- #

def is_spam_id3(title, artist, station_name, spam_patterns):
    t = (title or "").strip()
    a = (artist or "").strip()
    if not t or not a:
        return True
    if t.lower() in ("unknown", "none", "n/a") or a.lower() in ("unknown", "none", "n/a"):
        return True
    st = (station_name or "").strip().lower()
    if st and (t.lower() == st or a.lower() == st):
        return True
    combined = f"{t} {a}".lower()
    for pat in spam_patterns:
        if pat.lower() in combined:
            return True
    return False


def _keyword_in_text(kw, text):
    kw = (kw or "").strip().lower()
    if not kw or not text:
        return False
    return re.search(r"(?<!\w)" + re.escape(kw) + r"(?!\w)", text) is not None


def classify_station(entry, cfg):
    """
    Classifies a discovered station entry into:
      - 'preferred': matches preferred NRSC-5 type or preferred keywords
      - 'excluded':  matches excluded NRSC-5 type or excluded keywords
      - 'neutral':   unclassified / 'None' / 'Public' (kept for Pass 2 discovery!)
    Also checks RF and audio quality minimums separately.
    """
    flt = cfg["filters"]
    pref_types = {s.lower() for s in flt["preferred_nrsc5_types"]}
    excl_types = {s.lower() for s in flt["excluded_nrsc5_types"]}
    pref_kw = [s.lower() for s in flt["preferred_keywords"]]
    excl_kw = [s.lower() for s in flt["excluded_keywords"]]

    nrsc5_type = (entry.get("nrsc5_type") or "None").strip()
    nrsc5_type_low = nrsc5_type.lower()
    is_subprogram = int(entry.get("program", 0)) > 0

    # Build searchable text. SIS station_name & slogan belong to the HD1 carrier,
    # so for HD2+ subprograms do not apply carrier slogans to genre exclusions.
    genres_seen = [obs.get("genre", "") for obs in entry.get("id3_history", []) if obs.get("genre")]
    if is_subprogram:
        text_blob = " ".join(genres_seen).lower()
    else:
        text_blob = " ".join([
            entry.get("station_name", ""),
            entry.get("slogan", ""),
            " ".join(genres_seen),
        ]).lower()

    reasons = []
    genre_status = "neutral"

    if nrsc5_type_low in excl_types:
        genre_status = "excluded"
        reasons.append(f"excluded nrsc5_type={nrsc5_type}")
    elif nrsc5_type_low in pref_types:
        genre_status = "preferred"
        reasons.append(f"preferred nrsc5_type={nrsc5_type}")

    if genre_status == "neutral":
        for kw in excl_kw:
            if _keyword_in_text(kw, text_blob):
                genre_status = "excluded"
                reasons.append(f"excluded keyword '{kw.strip()}'")
                break

    if genre_status == "neutral":
        for kw in pref_kw:
            if _keyword_in_text(kw, text_blob):
                genre_status = "preferred"
                reasons.append(f"preferred keyword '{kw.strip()}'")
                break

    # RF & codec floor checks
    quality_ok = True
    mer = entry.get("mer_avg_db")
    br = entry.get("bitrate_avg_kbps")
    channels = entry.get("channels", 0)
    attempts = entry.get("probe_attempts", 0)
    lock_rate = entry.get("lock_rate_pct", 100.0)
    min_lock_rate = flt.get("min_lock_rate_pct", 50.0)
    access = (entry.get("access") or "public").lower()

    if access == "restricted":
        quality_ok = False
        reasons.append("restricted/encrypted audio service")
    if mer is None or mer < flt["min_mer_db"]:
        quality_ok = False
        reasons.append(f"MER {mer} < {flt['min_mer_db']} dB")
    if br is not None and br > 0 and br < flt["min_bitrate_kbps"]:
        quality_ok = False
        reasons.append(f"bitrate {br:.1f} < {flt['min_bitrate_kbps']} kbps")
    if flt["require_stereo"] and channels == 1:
        quality_ok = False
        reasons.append("mono-only stream")
    if attempts >= 2 and lock_rate < min_lock_rate:
        quality_ok = False
        reasons.append(f"lock rate {lock_rate:.0f}% < {min_lock_rate:.0f}%")

    entry["genre_status"] = genre_status
    entry["quality_ok"] = quality_ok
    entry["filter_reasons"] = reasons


def compute_prelim_score(entry, cfg):
    """Computes a 0-100 preliminary score from Pass 1 + Pass 2 data."""
    score = 0.0

    # Genre preference (0-25)
    g = entry.get("genre_status", "neutral")
    if g == "preferred":
        score += 25.0
    elif g == "neutral":
        score += 12.0

    # Audio quality: bitrate + HE-AAC 44.1 kHz + stereo (0-35)
    br = entry.get("bitrate_avg_kbps") or 0.0
    score += min(20.0, max(0.0, (br - 20.0) / 44.0 * 20.0))
    if entry.get("sample_rate", 0) >= 44100 or "he-aac" in (entry.get("audio_profile") or "").lower():
        score += 10.0
    if entry.get("channels", 0) >= 2:
        score += 5.0

    # RF stability: steady-state MER + worst-case MER + lock reliability across weather (0-20)
    mer = entry.get("mer_avg_db")
    mer_min = entry.get("mer_min_db")
    if mer is not None:
        eff_mer = 0.7 * mer + 0.3 * (mer_min if mer_min is not None else mer)
        score += min(14.0, max(0.0, (eff_mer - 8.0) / 10.0 * 14.0))
    lock_rate = entry.get("lock_rate_pct")
    if lock_rate is not None:
        score += (lock_rate / 100.0) * 6.0

    # ID3 hygiene from Pass 1 + Pass 2 (0-20)
    spam_pats = cfg["filters"]["id3_spam_patterns"]
    hist = entry.get("id3_history", [])
    clean_tracks = set()
    spam_count = 0
    for item in hist:
        if is_spam_id3(item.get("title"), item.get("artist"), entry.get("station_name"), spam_pats):
            spam_count += 1
        else:
            clean_tracks.add((item["title"].strip().lower(), item["artist"].strip().lower()))
    if len(clean_tracks) >= 2:
        score += 20.0
    elif len(clean_tracks) == 1:
        score += 12.0
    score -= min(10.0, spam_count * 3.0)

    entry["id3_clean_unique_tracks"] = len(clean_tracks)
    entry["id3_spam_count"] = spam_count
    entry["prelim_score"] = round(max(0.0, min(100.0, score)), 1)
    return entry["prelim_score"]


# ---------------------------------------------------------------------- #
# Pass 3: Acoustic DJ Intro/Outro Overlap Analysis                       #
# ---------------------------------------------------------------------- #

def parse_companion_txt(txt_path):
    data = {}
    if not os.path.isfile(txt_path):
        return data
    try:
        with open(txt_path, "r", encoding="utf-8") as f:
            for line in f:
                if ":" not in line:
                    continue
                k, v = line.split(":", 1)
                k, v = k.strip(), v.strip()
                try:
                    data[k] = float(v) if "." in v else int(v)
                except ValueError:
                    data[k] = v
    except OSError:
        pass
    return data


def detect_silence_gaps(m4a_path, noise_db=-35.0, min_dur=0.15):
    """Returns list of (start_sec, end_sec) silence intervals using ffmpeg silencedetect."""
    gaps = []
    if not shutil.which("ffmpeg"):
        return gaps
    try:
        p = subprocess.run(
            [
                "ffmpeg", "-v", "info", "-i", m4a_path,
                "-af", f"silencedetect=n={noise_db}dB:d={min_dur}",
                "-f", "null", "-",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        cur_start = None
        for line in p.stderr.splitlines():
            ms = RE_SILENCE_START.search(line)
            if ms:
                cur_start = float(ms.group(1))
                continue
            me = RE_SILENCE_END.search(line)
            if me and cur_start is not None:
                gaps.append((cur_start, float(me.group(1))))
                cur_start = None
    except (subprocess.TimeoutExpired, OSError):
        pass
    return gaps


def _extract_stereo_pcm_window(m4a_path, start_sec, dur_sec, sr=16000):
    if not HAS_NUMPY or dur_sec <= 1.0 or not shutil.which("ffmpeg"):
        return None
    try:
        p = subprocess.run(
            [
                "ffmpeg", "-v", "error",
                "-ss", f"{max(0.0, start_sec):.3f}",
                "-t", f"{dur_sec:.3f}",
                "-i", m4a_path,
                "-vn", "-f", "s16le", "-ac", "2", "-ar", str(sr), "-",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=20,
        )
        if not p.stdout or len(p.stdout) < sr * 2:
            return None
        raw = np.frombuffer(p.stdout, dtype=np.int16).astype(np.float32) / 32768.0
        n = (len(raw) // 2) * 2
        return raw[:n].reshape(-1, 2)
    except (subprocess.TimeoutExpired, OSError):
        return None


def _voice_window_metrics(stereo_pcm, sr=16000):
    """
    Measures broadcast DJ-mic signatures in a stereo PCM window:
      - speech_ms_db: Mid (L+R) vs Side (L-R) energy ratio in 300-3400 Hz speech band.
        Dry centered DJ voice over ducked stereo music spikes this metric.
      - speech_mod_idx: 3-6 Hz syllable-rate envelope modulation depth in speech band.
    """
    if stereo_pcm is None or len(stereo_pcm) < sr:
        return None

    left = stereo_pcm[:, 0]
    right = stereo_pcm[:, 1]
    mid = 0.5 * (left + right)
    side = 0.5 * (left - right)

    # Compute speech-band (300-3400 Hz) Mid/Side energy via FFT
    n = len(mid)
    win = np.hanning(n).astype(np.float32)
    freqs = np.fft.rfftfreq(n, d=1.0 / sr)
    band = (freqs >= 300.0) & (freqs <= 3400.0)

    mid_spec = np.abs(np.fft.rfft(mid * win))[band] ** 2
    side_spec = np.abs(np.fft.rfft(side * win))[band] ** 2
    mid_e = float(np.sum(mid_spec)) + 1e-12
    side_e = float(np.sum(side_spec)) + 1e-12
    speech_ms_db = 10.0 * math.log10(mid_e / side_e)

    # Syllable-rate (3-6 Hz) envelope modulation index on 20 ms frames
    hop = int(sr * 0.02)  # 50 Hz envelope sample rate
    n_frames = len(mid) // hop
    if n_frames < 25:
        mod_idx = 0.0
    else:
        frames = mid[: n_frames * hop].reshape(n_frames, hop)
        env = np.sqrt(np.mean(frames ** 2, axis=1) + 1e-12)
        env_mean = float(np.mean(env)) + 1e-12
        env_norm = (env - env_mean) / env_mean
        env_freqs = np.fft.rfftfreq(len(env_norm), d=0.02)
        syl_band = (env_freqs >= 3.0) & (env_freqs <= 6.0)
        tot_band = env_freqs >= 0.5
        syl_e = float(np.sum(np.abs(np.fft.rfft(env_norm))[syl_band] ** 2))
        tot_e = float(np.sum(np.abs(np.fft.rfft(env_norm))[tot_band] ** 2)) + 1e-12
        mod_idx = syl_e / tot_e

    return {"speech_ms_db": round(speech_ms_db, 2), "speech_mod_idx": round(mod_idx, 3)}


def analyze_recorded_song(m4a_path):
    """Analyzes a single recorded Pass 3 song for quality and DJ intro/outro overlap."""
    txt_path = os.path.splitext(m4a_path)[0] + ".txt"
    meta = parse_companion_txt(txt_path)
    q = probe_m4a_quality(m4a_path)

    total_dur = float(meta.get("total_duration_sec") or q.get("duration") or 0.0)
    off_front = float(meta.get("offset_front_sec") or 0.0)
    off_end = float(meta.get("offset_end_sec") or 0.0)
    song_end = max(off_front, total_dur - off_end)

    gaps = detect_silence_gaps(m4a_path)
    has_clean_intro_gap = any(
        (off_front - 12.0) <= ((s + e) * 0.5) <= (off_front + 12.0)
        for s, e in gaps
    )
    has_clean_outro_gap = any(
        (song_end - 12.0) <= ((s + e) * 0.5) <= (song_end + 12.0)
        for s, e in gaps
    )

    intro_ms_delta = None
    outro_ms_delta = None
    intro_mod_delta = None
    outro_mod_delta = None
    dj_intro_suspected = False
    dj_outro_suspected = False

    if HAS_NUMPY and total_dur >= 35.0 and q.get("channels", 2) >= 2:
        mid_center = 0.5 * (off_front + song_end)
        mid_pcm = _extract_stereo_pcm_window(m4a_path, max(0.0, mid_center - 10.0), 20.0)
        intro_pcm = _extract_stereo_pcm_window(m4a_path, max(0.0, off_front - 3.0), min(18.0, total_dur * 0.35))
        outro_pcm = _extract_stereo_pcm_window(m4a_path, max(0.0, song_end - 15.0), min(18.0, total_dur * 0.35))

        m_mid = _voice_window_metrics(mid_pcm)
        m_intro = _voice_window_metrics(intro_pcm)
        m_outro = _voice_window_metrics(outro_pcm)

        if m_mid and m_intro:
            intro_ms_delta = round(m_intro["speech_ms_db"] - m_mid["speech_ms_db"], 2)
            intro_mod_delta = round(m_intro["speech_mod_idx"] - m_mid["speech_mod_idx"], 3)
            # Flag suspected DJ talk-over if center mono speech band rises markedly without clean gap
            if not has_clean_intro_gap and intro_ms_delta >= 3.5 and intro_mod_delta >= 0.03:
                dj_intro_suspected = True

        if m_mid and m_outro:
            outro_ms_delta = round(m_outro["speech_ms_db"] - m_mid["speech_ms_db"], 2)
            outro_mod_delta = round(m_outro["speech_mod_idx"] - m_mid["speech_mod_idx"], 3)
            if not has_clean_outro_gap and outro_ms_delta >= 3.5 and outro_mod_delta >= 0.03:
                dj_outro_suspected = True

    return {
        "file": os.path.basename(m4a_path),
        "title": str(meta.get("title", "")),
        "artist": str(meta.get("artist", "")),
        "sbr_signaling": str(meta.get("sbr_signaling", "")),
        "profile": q["profile"],
        "sample_rate": q["sample_rate"],
        "channels": q["channels"],
        "bit_rate": q["bit_rate"],
        "total_duration_sec": round(total_dur, 2),
        "meta_duration_sec": round(float(meta.get("meta_duration_sec") or 0.0), 2),
        "has_clean_intro_gap": has_clean_intro_gap,
        "has_clean_outro_gap": has_clean_outro_gap,
        "intro_ms_delta_db": intro_ms_delta,
        "outro_ms_delta_db": outro_ms_delta,
        "intro_mod_delta": intro_mod_delta,
        "outro_mod_delta": outro_mod_delta,
        "dj_intro_suspected": dj_intro_suspected,
        "dj_outro_suspected": dj_outro_suspected,
    }


def compute_final_score(entry):
    """Combines Pass 1/2 preliminary score with Pass 3 music yield & DJ cleanliness."""
    prelim = entry.get("prelim_score", 0.0)
    p3 = entry.get("pass3")
    if not p3:
        entry["final_score"] = prelim
        return prelim

    # Re-weight: 50% RF/Audio/Genre/ID3 + 25% Music Yield + 25% DJ Cleanliness
    base_part = prelim * 0.50

    songs_hr = p3.get("songs_per_hour", 0.0)
    duty = p3.get("music_duty_cycle", 0.0)
    yield_part = min(15.0, (songs_hr / 12.0) * 15.0) + min(10.0, duty * 10.0)

    dj_clean = p3.get("dj_clean_pct")
    gap_pct = 0.5 * (p3.get("clean_intro_gap_pct", 0.0) + p3.get("clean_outro_gap_pct", 0.0))
    if dj_clean is not None:
        dj_part = (dj_clean / 100.0) * 18.0 + (gap_pct / 100.0) * 7.0
    else:
        dj_part = (gap_pct / 100.0) * 25.0

    # Penalize severe sync losses or CRC errors during extended listening
    penalties = min(15.0, p3.get("sync_losses", 0) * 3.0 + p3.get("crc_mismatches", 0) * 0.25)

    final = round(max(0.0, min(100.0, base_part + yield_part + dj_part - penalties)), 1)
    entry["final_score"] = final
    return final


# ---------------------------------------------------------------------- #
# State merging & pass runners                                           #
# ---------------------------------------------------------------------- #

def update_station_from_probe(state, probe, cfg):
    key = station_key(probe["freq_mhz"], probe["program"])
    entry = state["stations"].setdefault(key, {
        "key": key,
        "freq_mhz": probe["freq_mhz"],
        "program": probe["program"],
        "hd_label": f"HD{probe['program'] + 1}",
        "station_name": "",
        "slogan": "",
        "country": "",
        "fcc_facility_id": None,
        "access": "public",
        "nrsc5_type": "None",
        "audio_profile": "",
        "sample_rate": 0,
        "channels": 0,
        "sbr_preserved_pct": None,
        "probe_attempts": 0,
        "probe_locks": 0,
        "lock_rate_pct": 100.0,
        "mer_samples": [],
        "ber_samples": [],
        "bitrate_samples": [],
        "mer_avg_db": None,
        "mer_min_db": None,
        "ber_avg": None,
        "bitrate_avg_kbps": None,
        "crc_mismatches_total": 0,
        "commercial_events_total": 0,
        "id3_history": [],
        "observations": [],
        "genre_status": "neutral",
        "quality_ok": False,
        "filter_reasons": [],
        "prelim_score": 0.0,
        "final_score": 0.0,
        "pass3_sessions": [],
        "pass3_done_cycle": 0,
        "pass3": None,
    })

    entry["probe_attempts"] = entry.get("probe_attempts", 0) + 1
    if probe["synced"]:
        entry["probe_locks"] = entry.get("probe_locks", 0) + 1
    entry["lock_rate_pct"] = round(100.0 * entry["probe_locks"] / max(1, entry["probe_attempts"]), 1)

    if probe["station_name"]:
        entry["station_name"] = probe["station_name"]
    if probe["slogan"]:
        entry["slogan"] = probe["slogan"]
    if probe["country"]:
        entry["country"] = probe["country"]
    if probe["fcc_facility_id"] is not None:
        entry["fcc_facility_id"] = probe["fcc_facility_id"]

    svc = probe["services"].get(str(probe["program"]))
    if svc:
        if svc.get("access"):
            entry["access"] = svc["access"]
        if svc.get("nrsc5_type"):
            if entry["nrsc5_type"] in ("", "None", "Unknown") or svc["nrsc5_type"] != "None":
                entry["nrsc5_type"] = svc["nrsc5_type"]

    hdc = probe.get("hdc_info") or {}
    if hdc.get("audio_profile"):
        entry["audio_profile"] = hdc["audio_profile"]
    if hdc.get("sample_rate"):
        entry["sample_rate"] = max(entry.get("sample_rate", 0), hdc["sample_rate"])
    if hdc.get("channels"):
        entry["channels"] = max(entry.get("channels", 0), hdc["channels"])
    if hdc.get("frames_converted", 0) > 0:
        entry["sbr_preserved_pct"] = round(
            100.0 * hdc.get("sbr_preserved", 0) / hdc["frames_converted"], 1
        )

    probe_mers = [round(0.5 * (lo + hi), 2) for lo, hi in zip(probe["mer_lower_samples"], probe["mer_upper_samples"])]
    probe_pos_mers = [m for m in probe_mers if m > 0.0]
    entry["mer_samples"].extend(probe_mers)
    entry["ber_samples"].extend(probe["ber_samples"])
    entry["bitrate_samples"].extend(probe["bitrate_samples"])
    entry["crc_mismatches_total"] += probe["crc_mismatches"]
    entry["commercial_events_total"] += probe["commercial_events"]

    # Bound sample histories so JSON stays compact across multi-day runs
    entry["mer_samples"] = entry["mer_samples"][-240:]
    entry["ber_samples"] = entry["ber_samples"][-240:]
    entry["bitrate_samples"] = entry["bitrate_samples"][-240:]

    if entry["mer_samples"]:
        pos_mers = [m for m in entry["mer_samples"] if m > 0.0]
        steady = pos_mers or entry["mer_samples"]
        entry["mer_avg_db"] = round(statistics.median(steady), 2)
        entry["mer_min_db"] = round(min(steady), 2)
    if entry["ber_samples"]:
        entry["ber_avg"] = round(statistics.median(entry["ber_samples"]), 6)
    if entry["bitrate_samples"]:
        entry["bitrate_avg_kbps"] = round(statistics.mean(entry["bitrate_samples"]), 1)

    for snap in probe["id3_snapshots"]:
        entry["id3_history"].append(snap)
    entry["id3_history"] = entry["id3_history"][-120:]

    entry["observations"].append({
        "time": probe["timestamp"],
        "synced": probe["synced"],
        "elapsed_sec": probe["elapsed_sec"],
        "mer_avg_db": round(statistics.median(probe_pos_mers or probe_mers), 2) if probe_mers else None,
        "bitrate_avg_kbps": round(statistics.mean(probe["bitrate_samples"]), 1) if probe["bitrate_samples"] else None,
        "id3_count": len(probe["id3_snapshots"]),
    })
    entry["observations"] = entry["observations"][-60:]

    classify_station(entry, cfg)
    compute_prelim_score(entry, cfg)
    compute_final_score(entry)
    return entry


def record_probe_miss(state, freq_mhz, program, elapsed_sec, cfg):
    """Records a missed lock on a previously-discovered station so weather dropouts lower lock_rate_pct."""
    key = station_key(freq_mhz, program)
    entry = state["stations"].get(key)
    if not entry:
        return None
    entry["probe_attempts"] = entry.get("probe_attempts", 0) + 1
    entry["probe_locks"] = entry.get("probe_locks", 0)
    entry["lock_rate_pct"] = round(100.0 * entry["probe_locks"] / max(1, entry["probe_attempts"]), 1)
    entry["observations"].append({
        "time": utc_now_iso(),
        "synced": False,
        "elapsed_sec": elapsed_sec,
        "mer_avg_db": None,
        "bitrate_avg_kbps": None,
        "id3_count": 0,
    })
    entry["observations"] = entry["observations"][-60:]
    classify_station(entry, cfg)
    compute_prelim_score(entry, cfg)
    compute_final_score(entry)
    return entry


def aggregate_pass3_sessions(entry):
    """Aggregates all Pass 3 listening sessions across cycles/times-of-day into entry['pass3']."""
    sessions = entry.get("pass3_sessions") or []
    if not sessions:
        entry["pass3"] = None
        return None

    all_songs = []
    total_elapsed = 0.0
    total_music = 0.0
    total_sync_losses = 0
    total_crc = 0
    total_comm = 0

    for s in sessions:
        total_elapsed += float(s.get("elapsed_sec", 0.0))
        total_sync_losses += int(s.get("sync_losses", 0))
        total_crc += int(s.get("crc_mismatches", 0))
        total_comm += int(s.get("commercial_events", 0))
        for song in s.get("songs", []):
            all_songs.append(song)
            total_music += float(song.get("meta_duration_sec") or song.get("total_duration_sec") or 0.0)

    effective_sec = max(total_elapsed, total_music, 1.0)
    elapsed_hr = effective_sec / 3600.0
    n_songs = len(all_songs)

    clean_intro_gaps = sum(1 for x in all_songs if x.get("has_clean_intro_gap"))
    clean_outro_gaps = sum(1 for x in all_songs if x.get("has_clean_outro_gap"))
    voice_songs = [
        x for x in all_songs
        if x.get("intro_ms_delta_db") is not None or x.get("outro_ms_delta_db") is not None
    ]
    dj_clean_songs = sum(
        1 for x in voice_songs
        if not x.get("dj_intro_suspected") and not x.get("dj_outro_suspected")
    )
    intro_deltas = [x["intro_ms_delta_db"] for x in all_songs if x.get("intro_ms_delta_db") is not None]
    outro_deltas = [x["outro_ms_delta_db"] for x in all_songs if x.get("outro_ms_delta_db") is not None]

    agg = {
        "completed": bool(sessions[-1].get("completed")),
        "sessions_count": len(sessions),
        "last_started_local": sessions[-1].get("started_local", ""),
        "last_finished_local": sessions[-1].get("finished_local", ""),
        "elapsed_sec": round(total_elapsed, 2),
        "sync_losses": total_sync_losses,
        "crc_mismatches": total_crc,
        "commercial_events": total_comm,
        "songs_recorded": n_songs,
        "songs_per_hour": round(n_songs / elapsed_hr, 2),
        "music_duty_cycle": round(min(1.0, total_music / effective_sec), 3),
        "clean_intro_gap_pct": round(100.0 * clean_intro_gaps / n_songs, 1) if n_songs else 0.0,
        "clean_outro_gap_pct": round(100.0 * clean_outro_gaps / n_songs, 1) if n_songs else 0.0,
        "dj_clean_pct": round(100.0 * dj_clean_songs / len(voice_songs), 1) if voice_songs else None,
        "avg_intro_ms_delta_db": round(statistics.mean(intro_deltas), 2) if intro_deltas else None,
        "avg_outro_ms_delta_db": round(statistics.mean(outro_deltas), 2) if outro_deltas else None,
    }
    entry["pass3"] = agg
    return agg


def generate_freq_list(cfg, explicit_freqs=None):
    if explicit_freqs:
        return [round(float(x), 1) for x in explicit_freqs]
    start = cfg["band"]["freq_start_mhz"]
    end = cfg["band"]["freq_end_mhz"]
    step = cfg["band"]["freq_step_mhz"]
    freqs = []
    n = int(round((end - start) / step))
    for i in range(n + 1):
        freqs.append(round(start + i * step, 1))
    return freqs


def run_pass1(state, cfg, args, nrsc5_bin, hdc2aac_bin, logger, save_cb, cycle_num=1):
    freqs = generate_freq_list(cfg, args.freqs)
    max_prog = cfg["band"]["max_program"]
    passes = cfg["passes"]
    scanned = set(state.get("pass1_scanned_freqs", []))
    freq_probes = state.setdefault("freq_probes", {})

    logger.log(
        f"=== PASS 1 (cycle {cycle_num}): Full-band HD discovery "
        f"({len(freqs)} frequencies, HD1..HD{max_prog + 1}) ==="
    )
    for idx, freq in enumerate(freqs, 1):
        if STOP_REQUESTED:
            logger.log("Stop requested — checkpointing Pass 1 progress.")
            break
        freq_key = f"{freq:.1f}"
        if freq_key in scanned:
            continue

        logger.log(f"[Pass 1 c{cycle_num} {idx}/{len(freqs)}] Probing {freq:.1f} MHz HD1...")
        probe0 = run_nrsc5_probe(
            nrsc5_bin=nrsc5_bin,
            hdc2aac_bin=hdc2aac_bin,
            freq_mhz=freq,
            program=0,
            sync_timeout_sec=passes["pass1_sync_timeout_sec"],
            dwell_sec=passes["pass1_dwell_sec"],
            dump_hdc=True,
            early_stop_ready=True,
            wait_for_subprograms=(max_prog > 0),
            device_index=args.device_index,
            gain=args.gain,
            ppm=args.ppm,
            iq_file=args.iq_file,
            usb_settle_sec=passes["usb_settle_sec"],
            usb_retry_max=passes["usb_retry_max"],
            usb_retry_backoff_sec=passes["usb_retry_backoff_sec"],
            logger=logger,
        )

        if probe0["usb_error"]:
            logger.log(
                f"  -> [USB ERROR] Skipping {freq:.1f} MHz without recording miss "
                f"({probe0['usb_error_msg']})"
            )
            continue

        fp = freq_probes.setdefault(freq_key, {"attempts": 0, "locks": 0, "last_seen_utc": None})
        fp["attempts"] += 1
        sub_usb_error = False

        if probe0["synced"]:
            fp["locks"] += 1
            fp["last_seen_utc"] = probe0["timestamp"]
            e0 = update_station_from_probe(state, probe0, cfg)
            logger.log(
                f"  -> LOCKED {e0['key']} ({e0['station_name'] or 'unnamed'}) | "
                f"type={e0['nrsc5_type']} | MER={e0['mer_avg_db']} dB (min {e0['mer_min_db']}) | "
                f"lock={e0['lock_rate_pct']:.0f}% | "
                f"{e0['bitrate_avg_kbps']} kbps {e0['audio_profile']} {e0['sample_rate']}Hz {e0['channels']}ch | "
                f"status={e0['genre_status']} quality_ok={e0['quality_ok']}"
            )

            # Discover and probe subprograms (HD2..HD{max_prog+1}) advertised in SIG/SIS
            sub_progs = sorted(
                int(k) for k in probe0["services"].keys()
                if 0 < int(k) <= max_prog
            )
            for pnum in sub_progs:
                if STOP_REQUESTED:
                    break
                logger.log(f"  [Pass 1 subprogram] Probing {freq:.1f} MHz HD{pnum + 1}...")
                sub_probe = run_nrsc5_probe(
                    nrsc5_bin=nrsc5_bin,
                    hdc2aac_bin=hdc2aac_bin,
                    freq_mhz=freq,
                    program=pnum,
                    sync_timeout_sec=passes["pass1_sync_timeout_sec"],
                    dwell_sec=passes["pass1_subprogram_dwell_sec"],
                    dump_hdc=True,
                    early_stop_ready=True,
                    device_index=args.device_index,
                    gain=args.gain,
                    ppm=args.ppm,
                    iq_file=args.iq_file,
                    usb_settle_sec=passes["usb_settle_sec"],
                    usb_retry_max=passes["usb_retry_max"],
                    usb_retry_backoff_sec=passes["usb_retry_backoff_sec"],
                    logger=logger,
                )
                if sub_probe["usb_error"]:
                    sub_usb_error = True
                    logger.log(
                        f"    -> [USB ERROR] Skipping {freq:.1f} HD{pnum + 1} without recording miss "
                        f"({sub_probe['usb_error_msg']})"
                    )
                elif sub_probe["synced"]:
                    # Carry forward station name/slogan if subprogram short dwell missed SIS
                    if not sub_probe["station_name"]:
                        sub_probe["station_name"] = probe0["station_name"]
                    if not sub_probe["slogan"]:
                        sub_probe["slogan"] = probe0["slogan"]
                    if str(pnum) not in sub_probe["services"] and str(pnum) in probe0["services"]:
                        sub_probe["services"][str(pnum)] = probe0["services"][str(pnum)]
                    es = update_station_from_probe(state, sub_probe, cfg)
                    logger.log(
                        f"    -> {es['key']} ({es['station_name'] or 'unnamed'}) | "
                        f"type={es['nrsc5_type']} | lock={es['lock_rate_pct']:.0f}% | "
                        f"{es['bitrate_avg_kbps']} kbps {es['audio_profile']} {es['sample_rate']}Hz {es['channels']}ch | "
                        f"status={es['genre_status']} quality_ok={es['quality_ok']}"
                    )
                else:
                    record_probe_miss(state, freq, pnum, sub_probe["elapsed_sec"], cfg)
        else:
            # If this frequency previously had known HD programs, record missed lock due to weather/fade
            for pnum in range(max_prog + 1):
                missed = record_probe_miss(state, freq, pnum, probe0["elapsed_sec"], cfg)
                if missed and pnum == 0:
                    logger.log(
                        f"  -> FADED/MISSED previously known {missed['key']} "
                        f"(lock_rate now {missed['lock_rate_pct']:.0f}%)"
                    )
            logger.log(f"  -> No HD lock on {freq:.1f} MHz ({probe0['elapsed_sec']:.1f}s)")

        if not STOP_REQUESTED and not sub_usb_error:
            scanned.add(freq_key)
            state["pass1_scanned_freqs"] = sorted(scanned, key=float)
            state["last_updated"] = utc_now_iso()
            save_cb()


def select_pass2_candidates(state):
    cands = [
        e for e in state["stations"].values()
        if e.get("genre_status") != "excluded" and e.get("quality_ok")
    ]
    cands.sort(key=lambda e: (-e.get("prelim_score", 0.0), e["freq_mhz"], e["program"]))
    return cands


def run_pass2(state, cfg, args, nrsc5_bin, hdc2aac_bin, logger, save_cb, cycle_num=1):
    passes = cfg["passes"]
    cands = select_pass2_candidates(state)
    if not cands:
        logger.log(f"=== PASS 2 (cycle {cycle_num}): No eligible non-excluded high-quality stations to recheck. ===")
        return

    delay_min = args.pass2_delay if args.pass2_delay is not None else passes["pass2_delay_min"]
    rounds = args.pass2_rounds if args.pass2_rounds is not None else passes["pass2_rounds"]

    logger.log(
        f"=== PASS 2 (cycle {cycle_num}): Delayed genre & ID3 recheck "
        f"({len(cands)} candidates, {rounds} round(s)) ==="
    )
    for r in range(1, rounds + 1):
        if STOP_REQUESTED:
            break
        if delay_min > 0:
            logger.log(f"[Pass 2 c{cycle_num} r{r}/{rounds}] Waiting {delay_min:.1f} min before recheck...")
            rem = delay_min * 60.0
            while rem > 0 and not STOP_REQUESTED:
                step = min(60.0, rem)
                _interruptible_sleep(step)
                rem -= step
                if rem > 1.0 and not STOP_REQUESTED:
                    logger.log(f"  ... {rem / 60.0:.1f} min remaining before Pass 2 round {r}")
            if STOP_REQUESTED:
                break

        for idx, entry in enumerate(cands, 1):
            if STOP_REQUESTED:
                break
            logger.log(
                f"[Pass 2 c{cycle_num} r{r} {idx}/{len(cands)}] Rechecking {entry['key']} "
                f"({entry['station_name'] or 'unnamed'})..."
            )
            probe = run_nrsc5_probe(
                nrsc5_bin=nrsc5_bin,
                hdc2aac_bin=hdc2aac_bin,
                freq_mhz=entry["freq_mhz"],
                program=entry["program"],
                sync_timeout_sec=passes["pass1_sync_timeout_sec"] + 2.0,
                dwell_sec=passes["pass2_dwell_sec"],
                dump_hdc=True,
                early_stop_ready=False,
                device_index=args.device_index,
                gain=args.gain,
                ppm=args.ppm,
                iq_file=args.iq_file,
                usb_settle_sec=passes["usb_settle_sec"],
                usb_retry_max=passes["usb_retry_max"],
                usb_retry_backoff_sec=passes["usb_retry_backoff_sec"],
                logger=logger,
            )
            if probe["usb_error"]:
                logger.log(
                    f"  -> [USB ERROR] Skipping Pass 2 result for {entry['key']} without recording miss "
                    f"({probe['usb_error_msg']})"
                )
            elif probe["synced"]:
                updated = update_station_from_probe(state, probe, cfg)
                latest = updated["id3_history"][-1] if updated["id3_history"] else {}
                logger.log(
                    f"  -> {updated['key']} | score={updated['prelim_score']} | "
                    f"lock={updated['lock_rate_pct']:.0f}% | "
                    f"unique_clean_tracks={updated['id3_clean_unique_tracks']} | "
                    f"latest='{latest.get('artist', '')} - {latest.get('title', '')}' | "
                    f"status={updated['genre_status']}"
                )
            else:
                missed = record_probe_miss(state, entry["freq_mhz"], entry["program"], probe["elapsed_sec"], cfg)
                lr = missed["lock_rate_pct"] if missed else 0.0
                logger.log(f"  -> Lost/no lock on {entry['key']} during Pass 2 (lock_rate now {lr:.0f}%)")

            state["last_updated"] = utc_now_iso()
            save_cb()


def select_pass3_finalists(state, cfg, top_n):
    cands = [
        e for e in state["stations"].values()
        if e.get("genre_status") != "excluded" and e.get("quality_ok")
    ]
    cands.sort(
        key=lambda e: (
            0 if e.get("genre_status") == "preferred" else 1,
            -e.get("prelim_score", 0.0),
            -(e.get("bitrate_avg_kbps") or 0.0),
        )
    )
    return cands[:top_n]


def run_pass3(state, cfg, args, nrsc5_bin, hdc2aac_bin, logger, save_cb, cycle_num=1):
    passes = cfg["passes"]
    top_n = args.pass3_top_n if args.pass3_top_n is not None else passes["pass3_top_n"]
    dwell_min = args.pass3_dwell_min if args.pass3_dwell_min is not None else passes["pass3_dwell_min"]
    min_song_sec = args.pass3_min_song_sec if args.pass3_min_song_sec is not None else passes["pass3_min_song_sec"]
    keep_audio = args.keep_pass3_audio or passes["pass3_keep_audio"]

    finalists = select_pass3_finalists(state, cfg, top_n)
    if not finalists:
        logger.log(f"=== PASS 3 (cycle {cycle_num}): No finalists eligible for extended listening. ===")
        return

    logger.log(
        f"=== PASS 3 (cycle {cycle_num}): Extended listening & DJ overlap audit "
        f"({len(finalists)} finalists, {dwell_min:.1f} min each, numpy={'yes' if HAS_NUMPY else 'no'}) ==="
    )

    for idx, entry in enumerate(finalists, 1):
        if STOP_REQUESTED:
            break
        if entry.get("pass3_done_cycle", 0) >= cycle_num:
            logger.log(f"[Pass 3 c{cycle_num} {idx}/{len(finalists)}] Skipping {entry['key']} (already audited this cycle)")
            continue

        rec_dir = os.path.join(args.output_dir, "pass3_audio", f"c{cycle_num}_{entry['key']}")
        # Clear any stale partial audio from an aborted prior attempt of this cycle/station
        if os.path.isdir(rec_dir):
            shutil.rmtree(rec_dir, ignore_errors=True)
        os.makedirs(rec_dir, exist_ok=True)

        started_local = local_now_str()
        logger.log(
            f"[Pass 3 c{cycle_num} {idx}/{len(finalists)}] Listening to {entry['key']} "
            f"({entry['station_name'] or 'unnamed'}, {entry['nrsc5_type']}, "
            f"{entry['bitrate_avg_kbps']} kbps, lock={entry.get('lock_rate_pct', 100):.0f}%) "
            f"for {dwell_min:.1f} min..."
        )

        probe = run_nrsc5_probe(
            nrsc5_bin=nrsc5_bin,
            hdc2aac_bin=hdc2aac_bin,
            freq_mhz=entry["freq_mhz"],
            program=entry["program"],
            sync_timeout_sec=15.0,
            dwell_sec=dwell_min * 60.0,
            dump_hdc=False,
            early_stop_ready=False,
            record_dir=rec_dir,
            min_song_sec=min_song_sec,
            device_index=args.device_index,
            gain=args.gain,
            ppm=args.ppm,
            iq_file=args.iq_file,
            usb_settle_sec=passes["usb_settle_sec"],
            usb_retry_max=passes["usb_retry_max"],
            usb_retry_backoff_sec=passes["usb_retry_backoff_sec"],
            logger=logger,
        )

        if probe["usb_error"]:
            logger.log(
                f"  -> [USB ERROR] Aborting Pass 3 dwell for {entry['key']} without recording miss "
                f"({probe['usb_error_msg']})"
            )
            if not keep_audio:
                shutil.rmtree(rec_dir, ignore_errors=True)
            continue

        if STOP_REQUESTED:
            logger.log(
                f"  -> Stop requested mid-dwell for {entry['key']}; discarding partial Pass 3 session for clean resume."
            )
            if not keep_audio:
                shutil.rmtree(rec_dir, ignore_errors=True)
            break

        if probe["synced"]:
            update_station_from_probe(state, probe, cfg)
        else:
            record_probe_miss(state, entry["freq_mhz"], entry["program"], probe["elapsed_sec"], cfg)

        # Analyze all recorded M4A tracks from this dwell
        m4a_files = []
        for root, _, files in os.walk(rec_dir):
            for fname in sorted(files):
                if fname.lower().endswith(".m4a") and not fname.startswith("."):
                    m4a_files.append(os.path.join(root, fname))

        song_reports = [analyze_recorded_song(p) for p in m4a_files]
        total_music_sec = sum(
            (s["meta_duration_sec"] or s["total_duration_sec"]) for s in song_reports
        )
        effective_sec = max(probe["elapsed_sec"], total_music_sec, 1.0)
        elapsed_hr = effective_sec / 3600.0
        n_songs = len(song_reports)

        clean_intro_gaps = sum(1 for s in song_reports if s["has_clean_intro_gap"])
        clean_outro_gaps = sum(1 for s in song_reports if s["has_clean_outro_gap"])
        voice_songs = [
            s for s in song_reports
            if s["intro_ms_delta_db"] is not None or s["outro_ms_delta_db"] is not None
        ]
        dj_clean_songs = sum(
            1 for s in voice_songs
            if not s["dj_intro_suspected"] and not s["dj_outro_suspected"]
        )
        intro_deltas = [s["intro_ms_delta_db"] for s in song_reports if s["intro_ms_delta_db"] is not None]
        outro_deltas = [s["outro_ms_delta_db"] for s in song_reports if s["outro_ms_delta_db"] is not None]

        session_report = {
            "cycle": cycle_num,
            "completed": True,
            "started_local": started_local,
            "finished_local": local_now_str(),
            "elapsed_sec": probe["elapsed_sec"],
            "synced": probe["synced"],
            "sync_losses": probe["sync_losses"],
            "crc_mismatches": probe["crc_mismatches"],
            "commercial_events": probe["commercial_events"],
            "songs_recorded": n_songs,
            "songs_per_hour": round(n_songs / elapsed_hr, 2),
            "music_duty_cycle": round(min(1.0, total_music_sec / effective_sec), 3),
            "clean_intro_gap_pct": round(100.0 * clean_intro_gaps / n_songs, 1) if n_songs else 0.0,
            "clean_outro_gap_pct": round(100.0 * clean_outro_gaps / n_songs, 1) if n_songs else 0.0,
            "dj_clean_pct": round(100.0 * dj_clean_songs / len(voice_songs), 1) if voice_songs else None,
            "avg_intro_ms_delta_db": round(statistics.mean(intro_deltas), 2) if intro_deltas else None,
            "avg_outro_ms_delta_db": round(statistics.mean(outro_deltas), 2) if outro_deltas else None,
            "songs": song_reports,
        }
        entry.setdefault("pass3_sessions", []).append(session_report)
        entry["pass3_sessions"] = entry["pass3_sessions"][-20:]
        entry["pass3_done_cycle"] = cycle_num

        p3_agg = aggregate_pass3_sessions(entry)
        compute_final_score(entry)

        djc_log = f"{p3_agg['dj_clean_pct']:.0f}%" if (p3_agg and p3_agg["dj_clean_pct"] is not None) else "n/a"
        logger.log(
            f"  -> Pass 3 c{cycle_num} done for {entry['key']} (sessions={p3_agg['sessions_count']}): "
            f"+{n_songs} songs (agg {p3_agg['songs_per_hour']}/hr, duty={p3_agg['music_duty_cycle']*100:.0f}%), "
            f"clean_gaps={p3_agg['clean_intro_gap_pct']:.0f}%/{p3_agg['clean_outro_gap_pct']:.0f}%, "
            f"dj_clean={djc_log}, final_score={entry['final_score']}"
        )

        if not keep_audio:
            shutil.rmtree(rec_dir, ignore_errors=True)

        state["last_updated"] = utc_now_iso()
        save_cb()


# ---------------------------------------------------------------------- #
# Reports & candidate stations.conf generation                           #
# ---------------------------------------------------------------------- #

def render_markdown_report(state):
    stations = list(state["stations"].values())
    ranked = sorted(
        stations,
        key=lambda e: (
            0 if (e.get("genre_status") != "excluded" and e.get("quality_ok")) else 1,
            -e.get("final_score", 0.0),
            e["freq_mhz"],
            e["program"],
        ),
    )

    lines = [
        "# FM HD Radio Station Discovery Report",
        "",
        f"- **Last updated (UTC):** {state.get('last_updated', '')}",
        f"- **Cycles completed:** {state.get('cycles_completed', 0)} (current cycle: {state.get('current_cycle', 1)})",
        f"- **Frequencies scanned (current Pass 1):** {len(state.get('pass1_scanned_freqs', []))}",
        f"- **Total HD programs discovered:** {len(stations)}",
        "",
        "## Ranked Eligible Stations",
        "",
        "| Rank | Station | Callsign | NRSC-5 Type | Slogan | Audio | MER (min/med) | Lock% | Songs/hr | DJ Clean | Score | Status |",
        "|---:|---|---|---|---|---|---:|---:|---:|---:|---:|---|",
    ]

    rank = 0
    for e in ranked:
        if e.get("genre_status") == "excluded" or not e.get("quality_ok"):
            continue
        rank += 1
        p3 = e.get("pass3") or {}
        audio_desc = f"{e.get('bitrate_avg_kbps') or '?'}k {e.get('audio_profile') or '?'} {e.get('sample_rate') or '?'}Hz {e.get('channels') or '?'}ch"
        if e.get("mer_avg_db") is not None:
            mmin = e.get("mer_min_db")
            mer_str = f"{mmin:.1f}/{e['mer_avg_db']:.1f} dB" if mmin is not None else f"{e['mer_avg_db']:.1f} dB"
        else:
            mer_str = "—"
        lock_str = f"{e.get('lock_rate_pct', 100.0):.0f}% ({e.get('probe_locks', 0)}/{e.get('probe_attempts', 0)})"
        sph = f"{p3['songs_per_hour']:.1f}" if "songs_per_hour" in p3 else "—"
        djc = f"{p3['dj_clean_pct']:.0f}%" if p3.get("dj_clean_pct") is not None else "—"
        lines.append(
            f"| {rank} | `{e['freq_mhz']:.1f} {e['hd_label']}` | {e.get('station_name') or '—'} | "
            f"{e.get('nrsc5_type') or 'None'} | {(e.get('slogan') or '—')[:32]} | {audio_desc} | "
            f"{mer_str} | {lock_str} | {sph} | {djc} | **{e.get('final_score', 0.0):.1f}** | {e['genre_status']} |"
        )

    if rank == 0:
        lines.append("| — | *(none eligible yet)* | | | | | | | | | | |")

    lines.extend([
        "",
        "## All Discovered HD Programs (Full Local Landscape)",
        "",
        "| Station | Callsign | NRSC-5 Type | Slogan | Bitrate / Format | MER (min/med) | Lock% | Sample Tracks Seen | Filter Notes |",
        "|---|---|---|---|---|---:|---:|---|---|",
    ])

    for e in sorted(stations, key=lambda x: (x["freq_mhz"], x["program"])):
        audio_desc = f"{e.get('bitrate_avg_kbps') or '?'}k {e.get('audio_profile') or '?'} {e.get('sample_rate') or '?'}Hz {e.get('channels') or '?'}ch"
        if e.get("mer_avg_db") is not None:
            mmin = e.get("mer_min_db")
            mer_str = f"{mmin:.1f}/{e['mer_avg_db']:.1f} dB" if mmin is not None else f"{e['mer_avg_db']:.1f} dB"
        else:
            mer_str = "—"
        lock_str = f"{e.get('lock_rate_pct', 100.0):.0f}%"
        tracks = []
        seen = set()
        for h in e.get("id3_history", []):
            pair = f"{h.get('artist', '').strip()} - {h.get('title', '').strip()}".strip(" -")
            if pair and pair not in seen:
                seen.add(pair)
                tracks.append(pair)
            if len(tracks) >= 3:
                break
        notes = f"{e['genre_status']}; " + ", ".join(e.get("filter_reasons", []))
        lines.append(
            f"| `{e['freq_mhz']:.1f} {e['hd_label']}` | {e.get('station_name') or '—'} | "
            f"{e.get('nrsc5_type') or 'None'} | {(e.get('slogan') or '—')[:32]} | {audio_desc} | "
            f"{mer_str} | {lock_str} | {'; '.join(tracks)[:60] or '—'} | {notes} |"
        )

    lines.append("")
    return "\n".join(lines)


def render_stations_conf(state):
    eligible = [
        e for e in state["stations"].values()
        if e.get("genre_status") != "excluded" and e.get("quality_ok")
    ]
    eligible.sort(
        key=lambda e: (
            0 if e.get("genre_status") == "preferred" else 1,
            -e.get("final_score", 0.0),
            e["freq_mhz"],
            e["program"],
        )
    )

    lines = [
        "# Auto-generated candidate station priority list from scripts/discover_stations.py",
        f"# Generated (UTC): {state.get('last_updated', utc_now_iso())}",
        f"# Cycles completed: {state.get('cycles_completed', 0)}",
        "# Format: <frequency> <program_index> # <Station Name / Metrics>",
        "# Review this file and copy to stations.conf when satisfied.",
        "#",
    ]
    for e in eligible:
        p3 = e.get("pass3") or {}
        extra = []
        if e.get("nrsc5_type") and e["nrsc5_type"] != "None":
            extra.append(e["nrsc5_type"])
        if e.get("bitrate_avg_kbps"):
            extra.append(f"{e['bitrate_avg_kbps']:.0f}k {e.get('audio_profile') or ''}".strip())
        if e.get("mer_avg_db") is not None:
            extra.append(f"MER {e['mer_avg_db']:.1f}dB")
        if e.get("probe_attempts", 0) >= 2:
            extra.append(f"lock {e.get('lock_rate_pct', 100):.0f}%")
        if p3.get("songs_per_hour") is not None:
            extra.append(f"{p3['songs_per_hour']:.1f} songs/hr")
        if p3.get("dj_clean_pct") is not None:
            extra.append(f"DJ-clean {p3['dj_clean_pct']:.0f}%")
        extra.append(f"score {e.get('final_score', 0.0):.1f}")
        desc = f"{e.get('station_name') or 'HD'} {e['hd_label']} - " + ", ".join(extra)
        lines.append(f"{e['freq_mhz']:<5.1f} {e['program']}  # {desc}")

    lines.append("")
    return "\n".join(lines)


# ---------------------------------------------------------------------- #
# CLI entry point                                                        #
# ---------------------------------------------------------------------- #

def parse_args():
    p = argparse.ArgumentParser(
        description="Resilient multi-cycle 3-pass FM HD Radio station discovery & quality auditor"
    )
    p.add_argument("--config", default=DEFAULT_CONFIG_PATH, help="Path to scanner.conf.json")
    p.add_argument("--output-dir", default=os.path.join(REPO_ROOT, "discovery"),
                   help="Directory for discovery_data.json, discovery.log, discovery_report.md, stations.discovered.conf")
    p.add_argument("--pass", dest="which_pass", choices=["1", "2", "3", "all"], default="all",
                   help="Which pass(es) to run per cycle (default: all)")
    p.add_argument("--cycles", type=int, default=None,
                   help="Number of full Pass 1->2->3 cycles to run across changing weather/time (default from config: 3)")
    p.add_argument("--cycle-delay-min", type=float, default=None,
                   help="Minutes to wait between full cycles (default from config: 15)")
    p.add_argument("--resume", action="store_true",
                   help="Resume from existing discovery_data.json in --output-dir")
    p.add_argument("--loop", action="store_true",
                   help="Continuously re-run full Pass 1->2->3 discovery cycles indefinitely")
    p.add_argument("--loop-interval-hours", type=float, default=None,
                   help="Optional override for hours to sleep between --loop cycles (overrides --cycle-delay-min)")

    p.add_argument("--freqs", nargs="+", type=float, default=None,
                   help="Explicit list of FM frequencies (MHz) to scan instead of full band")
    p.add_argument("--max-program", type=int, default=None,
                   help="Highest program index to probe (0=HD1 only, 1=HD1+HD2, etc.)")
    p.add_argument("--pass2-delay", type=float, default=None,
                   help="Override Pass 2 delay in minutes")
    p.add_argument("--pass2-rounds", type=int, default=None,
                   help="Override number of Pass 2 recheck rounds")
    p.add_argument("--pass3-top-n", type=int, default=None,
                   help="Override number of Pass 3 finalists")
    p.add_argument("--pass3-dwell-min", type=float, default=None,
                   help="Override Pass 3 listening duration per finalist per cycle (minutes)")
    p.add_argument("--pass3-min-song-sec", type=float, default=None,
                   help="Override minimum song length in seconds for Pass 3 recording")
    p.add_argument("--keep-pass3-audio", action="store_true",
                   help="Keep recorded Pass 3 M4A tracks on disk for manual listening")

    p.add_argument("--nrsc5-bin", default=None, help="Path to nrsc5 binary")
    p.add_argument("--hdc2aac-bin", default=None, help="Path to hdc2aac binary")
    p.add_argument("-d", "--device-index", type=int, default=None, help="RTL-SDR device index")
    p.add_argument("-g", "--gain", type=float, default=None, help="RTL-SDR gain (dB)")
    p.add_argument("-p", "--ppm", type=int, default=None, help="RTL-SDR PPM correction")
    p.add_argument("--iq-file", default=None, help="Offline IQ file (-r) for testing without SDR hardware")
    return p.parse_args()


def main():
    signal.signal(signal.SIGINT, _handle_stop_signal)
    signal.signal(signal.SIGTERM, _handle_stop_signal)

    args = parse_args()
    cfg = load_config(args.config)
    if args.max_program is not None:
        cfg["band"]["max_program"] = args.max_program

    nrsc5_bin = find_binary(args.nrsc5_bin, os.path.join("build", "src", "nrsc5"), "nrsc5")
    hdc2aac_bin = find_binary(args.hdc2aac_bin, os.path.join("build", "src", "hdc2aac"), "hdc2aac")

    if not nrsc5_bin:
        print("ERROR: nrsc5 binary not found. Build nrsc5 or pass --nrsc5-bin.", file=sys.stderr)
        sys.exit(1)

    has_ffmpeg = bool(shutil.which("ffmpeg"))
    has_ffprobe = bool(shutil.which("ffprobe"))
    if args.which_pass in ("3", "all") and not has_ffmpeg:
        print("ERROR: ffmpeg not found in PATH (required for Pass 3 recording & analysis).", file=sys.stderr)
        sys.exit(1)

    os.makedirs(args.output_dir, exist_ok=True)
    data_path = os.path.join(args.output_dir, "discovery_data.json")
    report_path = os.path.join(args.output_dir, "discovery_report.md")
    conf_out_path = os.path.join(args.output_dir, "stations.discovered.conf")
    logger = Logger(os.path.join(args.output_dir, "discovery.log"))

    if not has_ffprobe:
        logger.log("[WARN] ffprobe not found in PATH; codec profile/sample-rate/channel checks will be limited.")

    if args.which_pass in ("2", "3") and not os.path.isfile(data_path):
        print(
            f"ERROR: {data_path} not found. Run --pass 1 (or --pass all) first to discover stations.",
            file=sys.stderr,
        )
        sys.exit(1)

    if os.path.isfile(data_path) and (args.resume or args.which_pass in ("2", "3")):
        with open(data_path, "r", encoding="utf-8") as f:
            state = json.load(f)
        state.setdefault("current_cycle", 1)
        state.setdefault("cycles_completed", 0)
        state.setdefault("freq_probes", {})
        state["config_snapshot"] = cfg
        # Re-apply current scanner.conf.json filters & scoring to all previously discovered stations
        for entry in state.get("stations", {}).values():
            classify_station(entry, cfg)
            compute_prelim_score(entry, cfg)
            compute_final_score(entry)
        logger.log(
            f"Loaded existing state from {data_path} "
            f"({len(state.get('stations', {}))} stations reclassified against current config, "
            f"cycles_completed={state['cycles_completed']})"
        )
    else:
        state = {
            "schema_version": 2,
            "created_utc": utc_now_iso(),
            "last_updated": utc_now_iso(),
            "config_snapshot": cfg,
            "current_cycle": 1,
            "cycles_completed": 0,
            "pass1_scanned_freqs": [],
            "freq_probes": {},
            "stations": {},
        }

    def save_all():
        atomic_write_json(data_path, state)
        atomic_write_text(report_path, render_markdown_report(state))
        atomic_write_text(conf_out_path, render_stations_conf(state))

    passes = cfg["passes"]
    if args.cycles is not None:
        target_cycles = max(1, args.cycles)
    elif args.which_pass != "all":
        target_cycles = 1
    else:
        target_cycles = max(1, int(passes.get("cycles", 3)))

    if args.loop_interval_hours is not None:
        cycle_delay_min = args.loop_interval_hours * 60.0
    elif args.cycle_delay_min is not None:
        cycle_delay_min = args.cycle_delay_min
    else:
        cycle_delay_min = float(passes.get("cycle_delay_min", 15.0))

    logger.log(
        f"Starting station discovery | pass={args.which_pass} | "
        f"cycles={'infinite (--loop)' if args.loop else target_cycles} | "
        f"cycle_delay={cycle_delay_min:.1f}m | nrsc5={nrsc5_bin} | "
        f"hdc2aac={hdc2aac_bin or 'missing'} | numpy={'yes' if HAS_NUMPY else 'no'} | output={args.output_dir}"
    )

    if args.which_pass != "all":
        cycle_num = max(1, state.get("current_cycle", 1))
        logger.log(f"================ STEPPED PASS {args.which_pass} (CYCLE #{cycle_num}) ================")
        if args.which_pass == "1":
            run_pass1(state, cfg, args, nrsc5_bin, hdc2aac_bin, logger, save_all, cycle_num=cycle_num)
        elif args.which_pass == "2":
            run_pass2(state, cfg, args, nrsc5_bin, hdc2aac_bin, logger, save_all, cycle_num=cycle_num)
        elif args.which_pass == "3":
            run_pass3(state, cfg, args, nrsc5_bin, hdc2aac_bin, logger, save_all, cycle_num=cycle_num)
            if not STOP_REQUESTED:
                state["cycles_completed"] = max(state.get("cycles_completed", 0), cycle_num)
        state["last_updated"] = utc_now_iso()
        save_all()
        logger.log(f"Pass {args.which_pass} saved -> {report_path} & {conf_out_path}")
        return

    cycles_run_this_exec = 0
    while not STOP_REQUESTED:
        if args.resume and cycles_run_this_exec == 0:
            cycle_num = max(1, state.get("current_cycle", 1))
            if state.get("cycles_completed", 0) >= cycle_num:
                cycle_num = state["cycles_completed"] + 1
                state["current_cycle"] = cycle_num
                state["pass1_scanned_freqs"] = []
        elif cycles_run_this_exec == 0 and not args.resume:
            cycle_num = state.get("current_cycle", 1)
        else:
            cycle_num = state.get("cycles_completed", 0) + 1
            state["current_cycle"] = cycle_num
            # Fresh full-band Pass 1 sweep each new cycle to catch overnight weather/propagation shifts
            state["pass1_scanned_freqs"] = []

        if not args.loop and state.get("cycles_completed", 0) >= target_cycles:
            logger.log(f"Target cycles ({target_cycles}) already completed. Nothing more to do.")
            break

        cycles_run_this_exec += 1
        logger.log(
            f"================ DISCOVERY CYCLE #{cycle_num}"
            f"{'' if args.loop else f' / {target_cycles}'} ================"
        )

        run_pass1(state, cfg, args, nrsc5_bin, hdc2aac_bin, logger, save_all, cycle_num=cycle_num)
        if not STOP_REQUESTED:
            run_pass2(state, cfg, args, nrsc5_bin, hdc2aac_bin, logger, save_all, cycle_num=cycle_num)
        if not STOP_REQUESTED:
            run_pass3(state, cfg, args, nrsc5_bin, hdc2aac_bin, logger, save_all, cycle_num=cycle_num)

        if not STOP_REQUESTED:
            state["cycles_completed"] = max(state.get("cycles_completed", 0), cycle_num)

        state["last_updated"] = utc_now_iso()
        save_all()
        logger.log(f"Cycle #{cycle_num} saved -> {report_path} & {conf_out_path}")

        if STOP_REQUESTED:
            break
        if not args.loop and state["cycles_completed"] >= target_cycles:
            break
        if cycle_delay_min > 0:
            logger.log(f"Waiting {cycle_delay_min:.1f} min before starting Cycle #{cycle_num + 1} (fresh Pass 1 sweep)...")
            _interruptible_sleep(cycle_delay_min * 60.0)


if __name__ == "__main__":
    main()
