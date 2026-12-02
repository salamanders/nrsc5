#!/usr/bin/env python3
"""
trimmer.py - Jukebox Builder for NRSC5 Broadcast Recordings

Enforces the strict "2-Airing Rule" to build a curated, sample-accurate Jukebox:
1. Scans raw broadcast recordings in RECORDINGS_DIR (captured with 15s pre/post padding).
2. For any song not yet in JUKEBOX_DIR:
   - If < 2 takes exist: Waits for a 2nd airing (no guessing with silence detection).
   - If 2+ takes exist: Aligns candidate pairs using FFT cross-correlation to find the exact
     sample-accurate divergence cliff (where ads/DJ banter end and studio music begins/ends).
   - If correlation confidence >= threshold (default 0.85): Losslessly extracts (-c copy)
     the pristine track into JUKEBOX_DIR/<Artist>/<Title>.m4a with companion .txt metadata.
3. Completely non-destructive: Never modifies or deletes raw captures.
4. Skips tracks already verified in JUKEBOX_DIR.
"""

import os
import sys
import argparse
import subprocess
import re
import time
import numpy as np
from scipy import signal

RECORDINGS_DIR = "/home/benjamin/nrsc5/recordings/raw"
JUKEBOX_DIR = "/home/benjamin/nrsc5/jukebox"
SAMPLE_RATE = 11025  # Low-res PCM mono for fast, lightweight FFT correlation
WINDOW_MS = 60       # Window size for correlation sliding search
STEP_MS = 20         # Step size for sliding search
CONFIDENCE_THRESHOLD = 0.85
INTRO_LOSS_TOLERANCE_SEC = 2.0  # Max intro/outro loss before preferring a cleaner take over higher bitrate/SBR


def run_cmd(cmd):
    res = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    return res.returncode, res.stdout, res.stderr


def get_audio_duration(file_path):
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrappers=1:nokey=1",
        file_path
    ]
    code, out, _ = run_cmd(cmd)
    try:
        return float(out.strip())
    except (ValueError, TypeError):
        return 0.0


def get_audio_quality(file_path):
    """Probes audio stream profile, sample rate, channels, and bitrate via ffprobe."""
    cmd = [
        "ffprobe", "-v", "error",
        "-select_streams", "a:0",
        "-show_entries", "stream=profile,sample_rate,channels,bit_rate",
        "-of", "default=noprint_wrappers=1",
        file_path
    ]
    code, out, _ = run_cmd(cmd)
    profile = ""
    sample_rate = 0
    channels = 0
    bit_rate = 0
    if code == 0:
        for line in out.splitlines():
            if "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k == "profile":
                profile = v
            elif k == "sample_rate":
                try:
                    sample_rate = int(v)
                except ValueError:
                    pass
            elif k == "channels":
                try:
                    channels = int(v)
                except ValueError:
                    pass
            elif k == "bit_rate":
                try:
                    bit_rate = int(v)
                except ValueError:
                    pass
    is_he_aac = (sample_rate >= 44100) or ("he-aac" in profile.lower())
    return {
        "profile": profile or ("HE-AAC" if is_he_aac else "LC"),
        "sample_rate": sample_rate,
        "channels": channels,
        "bit_rate": bit_rate,
        "is_he_aac": is_he_aac,
    }


def get_file_comment(file_path):
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format_tags=comment",
        "-of", "default=noprint_wrappers=1:nokey=1",
        file_path
    ]
    code, out, _ = run_cmd(cmd)
    return out.strip() if code == 0 else ""


def parse_companion_txt(txt_path):
    data = {}
    if not os.path.isfile(txt_path):
        return data
    try:
        with open(txt_path, "r", encoding="utf-8") as f:
            for line in f:
                if ":" in line:
                    k, v = line.split(":", 1)
                    k = k.strip()
                    v = v.strip()
                    try:
                        if "." in v:
                            data[k] = float(v)
                        else:
                            data[k] = int(v)
                    except ValueError:
                        data[k] = v
    except Exception:
        pass
    return data


def extract_pcm(file_path, sample_rate=SAMPLE_RATE, max_duration=None):
    cmd = [
        "ffmpeg", "-v", "error",
        "-i", file_path,
        "-vn",
        "-f", "s16le",
        "-ac", "1",
        "-ar", str(sample_rate)
    ]
    if max_duration:
        cmd.extend(["-t", str(max_duration)])
    cmd.append("-")

    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    raw_data, _ = proc.communicate()
    if not raw_data:
        return np.array([], dtype=np.float32)

    samples = np.frombuffer(raw_data, dtype=np.int16).astype(np.float32)
    max_val = np.max(np.abs(samples))
    if max_val > 0:
        samples /= max_val
    return samples


def compute_energy_envelope(pcm, sr=SAMPLE_RATE, fps=100):
    """Computes a smoothed root-mean-square (RMS) energy envelope and its exact frame rate."""
    hop = max(1, int(sr / fps))
    actual_fps = sr / float(hop)
    win = max(1, int(sr * 0.05))  # 50ms smoothing window
    if len(pcm) < win:
        return np.array([], dtype=np.float32), np.array([], dtype=np.float32), actual_fps

    sq = pcm ** 2
    kernel = np.ones(win, dtype=np.float32) / win
    smoothed = np.convolve(sq, kernel, mode="same")
    rms = np.sqrt(np.maximum(0.0, smoothed))[::hop]
    rms_norm = rms - np.mean(rms)
    norm = np.linalg.norm(rms_norm)
    if norm > 0:
        rms_norm = rms_norm / norm
    return rms, rms_norm, actual_fps


def _get_cached_envelope(file_path, fps=100, pcm_cache=None):
    if pcm_cache is not None and file_path in pcm_cache:
        return pcm_cache[file_path]
    pcm = extract_pcm(file_path)
    dur = len(pcm) / float(SAMPLE_RATE)
    raw_env, env, actual_fps = compute_energy_envelope(pcm, SAMPLE_RATE, fps=fps)
    res = (dur, raw_env, env, actual_fps)
    if pcm_cache is not None:
        pcm_cache[file_path] = res
    return res


def multi_capture_alignment(file1, file2, verbose=False, pcm_cache=None):
    target_fps = 100  # ~10ms resolution
    dur1, raw_env1, env1, actual_fps = _get_cached_envelope(file1, fps=target_fps, pcm_cache=pcm_cache)
    dur2, raw_env2, env2, _ = _get_cached_envelope(file2, fps=target_fps, pcm_cache=pcm_cache)

    if dur1 < 45.0 or dur2 < 45.0:
        if verbose:
            print(f"    [ALIGN DEBUG] Durations too short ({dur1:.1f}s, {dur2:.1f}s)")
        return None

    min_frames = int(40.0 * actual_fps)
    if len(raw_env1) < min_frames or len(raw_env2) < min_frames:
        return None

    # Step 1: Global Time Alignment using centered adaptive anchor + normalized cross-correlation (ZNCC)
    anchor_sec = min(30.0, dur1 * 0.40)
    anchor_len = max(int(10.0 * actual_fps), int(anchor_sec * actual_fps))
    anchor_start = int(max(15.0, (dur1 - anchor_sec) * 0.5) * actual_fps)
    if anchor_start + anchor_len > len(raw_env1):
        anchor_start = max(0, (len(raw_env1) - anchor_len) // 2)
    anchor_len = min(anchor_len, len(raw_env1) - anchor_start, len(raw_env2))
    if anchor_len < int(10.0 * actual_fps):
        return None

    anchor = raw_env1[anchor_start : anchor_start + anchor_len].astype(np.float64)
    anchor = anchor - np.mean(anchor)
    a_norm = float(np.linalg.norm(anchor))
    if a_norm <= 1e-6:
        return None
    anchor = anchor / a_norm

    # Zero-mean normalized sliding cross-correlation over raw_env2 so loud ads cannot bias argmax
    env2_f64 = raw_env2.astype(np.float64)
    num = signal.fftconvolve(env2_f64, anchor[::-1], mode="valid")
    cs = np.concatenate(([0.0], np.cumsum(env2_f64)))
    cs2 = np.concatenate(([0.0], np.cumsum(env2_f64 ** 2)))
    win_sum = cs[anchor_len:] - cs[:-anchor_len]
    win_sq = cs2[anchor_len:] - cs2[:-anchor_len]
    win_var = np.maximum(0.0, win_sq - (win_sum ** 2) / float(anchor_len))
    denom = np.sqrt(win_var)
    ncc = np.zeros_like(num, dtype=np.float64)
    valid_mask = denom > 1e-4
    ncc[valid_mask] = num[valid_mask] / denom[valid_mask]

    peak_idx = int(np.argmax(ncc))
    norm_corr = float(ncc[peak_idx])

    offset_frames = peak_idx - anchor_start
    offset_sec = offset_frames / actual_fps

    def local_correlation(slice1, slice2):
        if len(slice1) != len(slice2) or len(slice1) == 0:
            return 0.0
        s1 = slice1 - np.mean(slice1)
        s2 = slice2 - np.mean(slice2)
        n1 = float(np.linalg.norm(s1))
        n2 = float(np.linalg.norm(s2))
        if n1 > 1e-4 and n2 > 1e-4:
            return float(np.dot(s1, s2) / (n1 * n2))
        # Silence/near-constant audio carries no musical structure; never treat as correlated music
        return 0.0

    eval_win = max(1, int(0.6 * actual_fps))  # 600ms window
    step = 4                                  # ~40ms step

    if verbose:
        print(f"    [ALIGN DEBUG] Envelope ZNCC norm_corr={norm_corr:.4f}, offset={offset_sec:.3f}s (fps={actual_fps:.3f})")

    if norm_corr < 0.65:
        if verbose:
            print(f"    [ALIGN DEBUG] norm_corr {norm_corr:.4f} < 0.65, insufficient correlation")
        return None

    # Step 2: Search for intro boundary in [0s, 25s] window with 2-window confirmation
    intro_scan_end = min(int(25.0 * actual_fps), int(dur1 * 0.3 * actual_fps), len(raw_env1) - eval_win)
    trim_start = 0.0
    intro_confirmed = False
    for f in range(0, max(0, intro_scan_end), step):
        f2 = f + offset_frames
        if f2 >= 0 and (f + eval_win) <= len(raw_env1) and (f2 + eval_win) <= len(raw_env2):
            r = local_correlation(raw_env1[f : f + eval_win], raw_env2[f2 : f2 + eval_win])
            if r > 0.70:
                f_next = f + eval_win
                f2_next = f_next + offset_frames
                if (f_next + eval_win) <= len(raw_env1) and f2_next >= 0 and (f2_next + eval_win) <= len(raw_env2):
                    r_next = local_correlation(raw_env1[f_next : f_next + eval_win], raw_env2[f2_next : f2_next + eval_win])
                    if r_next > 0.70:
                        trim_start = max(0.0, (f - step) / actual_fps)
                        intro_confirmed = True
                        break

    # Step 3: Search for outro boundary in [dur - 35s, dur] window with 2-window confirmation
    outro_scan_start = max(int((dur1 - 35.0) * actual_fps), int(dur1 * 0.7 * actual_fps))
    trim_end = dur1
    outro_confirmed = False
    for f in range(outro_scan_start, max(outro_scan_start, len(raw_env1) - eval_win), step):
        f2 = f + offset_frames
        if f2 >= 0 and (f + eval_win) <= len(raw_env1) and (f2 + eval_win) <= len(raw_env2):
            r = local_correlation(raw_env1[f : f + eval_win], raw_env2[f2 : f2 + eval_win])
            if r < 0.40:
                f_next = f + eval_win
                f2_next = f_next + offset_frames
                if (f_next + eval_win) <= len(raw_env1) and f2_next >= 0 and (f2_next + eval_win) <= len(raw_env2):
                    r_next = local_correlation(raw_env1[f_next : f_next + eval_win], raw_env2[f2_next : f2_next + eval_win])
                    if r_next < 0.40:
                        trim_end = f / actual_fps
                        outro_confirmed = True
                        break

    confidence = min(0.99, norm_corr)
    trimmed_len = trim_end - trim_start
    if trimmed_len < 40.0:
        confidence = 0.40

    if verbose:
        print(
            f"    [ALIGN DEBUG] Divergence points: start={trim_start:.2f}s (confirmed={intro_confirmed}), "
            f"end={trim_end:.2f}s (confirmed={outro_confirmed}), conf={confidence:.2f}"
        )

    return {
        "method": "cross_correlation_divergence",
        "primary_file": file1,
        "compared_file": file2,
        "trim_start": trim_start,
        "trim_end": trim_end,
        "intro_confirmed": intro_confirmed,
        "outro_confirmed": outro_confirmed,
        "confidence": confidence,
        "offset_sec": offset_sec,
        "norm_corr": norm_corr,
        "duration": dur1
    }


def find_raw_song_groups(base_dir, min_age_sec=0.0):
    """Finds all raw takes in base_dir grouped by (artist, clean_title)."""
    groups = {}
    if not os.path.isdir(base_dir):
        return groups

    now = time.time()
    for root, dirs, files in os.walk(base_dir):
        for f in sorted(files):
            if f.lower().endswith(".m4a") and not f.startswith("."):
                full_path = os.path.join(root, f)
                try:
                    st = os.stat(full_path)
                    if st.st_size <= 1024:
                        continue
                    if min_age_sec > 0.0:
                        txt_path = os.path.splitext(full_path)[0] + ".txt"
                        if not os.path.isfile(txt_path) and (now - st.st_mtime) < min_age_sec:
                            continue
                except OSError:
                    continue

                rel_path = os.path.relpath(full_path, base_dir)
                parts = rel_path.split(os.sep)
                artist = parts[0] if len(parts) >= 2 else "Unknown"

                raw_name = os.path.splitext(parts[-1])[0]
                clean_title = re.sub(r"_(?:\d{3}|\d{9,10})$", "", raw_name)
                key = (artist, clean_title)
                if key not in groups:
                    groups[key] = []
                groups[key].append(full_path)

    for key in groups:
        groups[key].sort()

    return groups


def execute_lossless_trim(input_path, trim_start, trim_end, out_path, trim_comment=None):
    out_dir = os.path.dirname(out_path)
    os.makedirs(out_dir, exist_ok=True)
    tmp_out = os.path.join(out_dir, f".trimmed.{os.path.basename(out_path)}.tmp.m4a")
    cmd = [
        "ffmpeg", "-y", "-v", "error",
        "-ss", f"{trim_start:.3f}",
        "-to", f"{trim_end:.3f}",
        "-i", input_path,
        "-c", "copy",
        "-map", "0",
        "-avoid_negative_ts", "make_zero",
    ]
    if trim_comment:
        cmd.extend(["-metadata", f"comment={trim_comment}"])
    cmd.append(tmp_out)

    code, _, err = run_cmd(cmd)
    if code != 0 or not os.path.isfile(tmp_out) or os.path.getsize(tmp_out) <= 1024:
        if err and err.strip():
            print(f"    [FFMPEG ERROR] {err.strip()}", file=sys.stderr)
        if os.path.isfile(tmp_out):
            try:
                os.unlink(tmp_out)
            except OSError:
                pass
        return False

    os.replace(tmp_out, out_path)
    return True


def write_jukebox_companion_txt(txt_path, trim_info, artist, title):
    q = trim_info.get("primary_quality") or {}
    lines = [
        f"title: {title}",
        f"artist: {artist}",
        "trim_status: trimmed",
        f"trim_start_sec: {trim_info['trim_start']:.3f}",
        f"trim_end_sec: {trim_info['trim_end']:.3f}",
        f"trimmed_duration_sec: {(trim_info['trim_end'] - trim_info['trim_start']):.3f}",
        f"trim_method: {trim_info['method']}",
        f"trim_confidence: {trim_info['confidence']:.2f}",
        f"source_take: {os.path.basename(trim_info['primary_file'])}",
        f"source_profile: {q.get('profile', 'unknown')}",
        f"source_sample_rate: {q.get('sample_rate', 0)}",
        f"source_channels: {q.get('channels', 0)}",
        f"source_bit_rate: {q.get('bit_rate', 0)}",
        f"compared_take: {os.path.basename(trim_info['compared_file'])}",
        f"norm_corr: {trim_info.get('norm_corr', 0.0):.4f}"
    ]
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def select_best_alignment(valid_aligns, qualities, intro_loss_tolerance=INTRO_LOSS_TOLERANCE_SEC):
    """
    Ranks validated alignment pairs to prefer confirmed bounds and higher audio
    quality (44.1 kHz HE-AAC, stereo, higher bitrate tier) without sacrificing
    a clean intro/outro when a DJ talked over a higher-quality take.
    """
    if not valid_aligns:
        return None

    confirmed = [a for a in valid_aligns if a.get("intro_confirmed") and a.get("outro_confirmed")]
    ref_pool = confirmed if confirmed else valid_aligns
    max_trimmed_dur = max(a["trim_end"] - a["trim_start"] for a in ref_pool)

    def rank_key(a):
        q = qualities.get(a["primary_file"], {})
        trimmed_dur = a["trim_end"] - a["trim_start"]
        bounds_confirmed = 1 if (a.get("intro_confirmed") and a.get("outro_confirmed")) else 0
        clean_bounds = 1 if trimmed_dur >= (max_trimmed_dur - intro_loss_tolerance) else 0
        quality_tier = 1 if q.get("is_he_aac") else 0
        stereo_tier = 1 if q.get("channels", 2) >= 2 else 0
        bitrate_tier = q.get("bit_rate", 0) // 16000
        return (
            bounds_confirmed,
            clean_bounds,
            quality_tier,
            stereo_tier,
            q.get("sample_rate", 0),
            bitrate_tier,
            round(a["confidence"], 2),
            round(trimmed_dur, 1),
            q.get("bit_rate", 0),
        )

    best = max(valid_aligns, key=rank_key)
    best["primary_quality"] = qualities.get(best["primary_file"], {})
    return best


def analyze_song(artist, title, raw_paths, jukebox_dir, threshold=CONFIDENCE_THRESHOLD, verbose=False):
    """
    Evaluates a song group according to the 2-Airing Rule.
    Returns decision dict.
    """
    canonical_m4a = os.path.join(jukebox_dir, artist, f"{title}.m4a")
    canonical_txt = os.path.join(jukebox_dir, artist, f"{title}.txt")

    # 1. Already verified in Jukebox?
    if os.path.isfile(canonical_m4a):
        txt_data = parse_companion_txt(canonical_txt)
        dur = txt_data.get("trimmed_duration_sec")
        if dur is None:
            dur = get_audio_duration(canonical_m4a)
        conf = txt_data.get("trim_confidence", 1.0)
        method = txt_data.get("trim_method", "cross_correlation_divergence")
        return {
            "status": "already_in_jukebox",
            "canonical_m4a": canonical_m4a,
            "canonical_txt": canonical_txt,
            "duration": dur,
            "confidence": conf,
            "method": method,
            "raw_takes_count": len(raw_paths)
        }

    # 2. Strict 2-Airing Rule: < 2 takes cannot be verified
    if len(raw_paths) < 2:
        return {
            "status": "pending_second_airing",
            "duration": 0.0,
            "confidence": 0.0,
            "raw_takes_count": len(raw_paths),
            "primary_file": raw_paths[0] if raw_paths else None
        }

    # 3. 2+ takes exist: Probe stream quality and run pairwise cross-correlation
    qualities = {p: get_audio_quality(p) for p in raw_paths}
    ordered_paths = sorted(
        raw_paths,
        key=lambda p: (
            -int(qualities[p]["is_he_aac"]),
            -int(qualities[p].get("channels", 2) >= 2),
            -qualities[p]["sample_rate"],
            -qualities[p]["bit_rate"],
            p,
        ),
    )

    pcm_cache = {}
    valid_aligns = []
    best_rejected_conf = 0.0
    for i in range(len(ordered_paths)):
        for j in range(len(ordered_paths)):
            if i == j:
                continue
            if verbose:
                q_i = qualities[ordered_paths[i]]
                print(f"    [ANALYZE] Correlating: {os.path.basename(ordered_paths[i])} "
                      f"({q_i['profile']} {q_i['sample_rate']}Hz {q_i.get('channels', 0)}ch) "
                      f"vs {os.path.basename(ordered_paths[j])}")
            align_res = multi_capture_alignment(
                ordered_paths[i], ordered_paths[j], verbose=verbose, pcm_cache=pcm_cache
            )
            if align_res:
                if align_res["confidence"] >= threshold:
                    valid_aligns.append(align_res)
                elif align_res["confidence"] > best_rejected_conf:
                    best_rejected_conf = align_res["confidence"]

    best_align = select_best_alignment(valid_aligns, qualities)
    if best_align and best_align["confidence"] >= threshold:
        best_align["status"] = "ready_to_mint"
        best_align["canonical_m4a"] = canonical_m4a
        best_align["canonical_txt"] = canonical_txt
        best_align["raw_takes_count"] = len(raw_paths)
        return best_align

    # 4. Takes exist but correlation failed to meet quality threshold
    return {
        "status": "correlation_ambiguous",
        "duration": 0.0,
        "confidence": best_rejected_conf,
        "raw_takes_count": len(raw_paths),
        "primary_file": ordered_paths[0]
    }


def process_library(recordings_dir, jukebox_dir, is_apply=False, threshold=CONFIDENCE_THRESHOLD,
                    song_filter=None, artist_filter=None, title_filter=None, verbose=False, quiet=False,
                    min_age_sec=0.0, ambiguous_cache=None):
    groups = find_raw_song_groups(recordings_dir, min_age_sec=min_age_sec)
    total_groups = len(groups)

    if not quiet:
        print(f"[JUKEBOX BUILDER] Scanning {total_groups} unique songs in {recordings_dir}...")
        print(f"[JUKEBOX BUILDER] Output jukebox directory: {jukebox_dir}")
        print(f"[JUKEBOX BUILDER] Quality mode: Strict 2-Airing Cross-Correlation (threshold >= {threshold:.2f})\n")

    already_jukebox_count = 0
    mintable_count = 0
    minted_count = 0
    waiting_count = 0
    ambiguous_count = 0

    for (artist, title), paths in sorted(groups.items()):
        if artist_filter and artist_filter.lower() != artist.lower():
            continue
        if title_filter and title_filter.lower() != title.lower():
            continue
        if song_filter and (song_filter.lower() not in title.lower() and song_filter.lower() not in artist.lower()):
            continue

        key = (artist, title)
        path_sig = tuple(paths)
        if ambiguous_cache is not None and ambiguous_cache.get(key) == path_sig:
            ambiguous_count += 1
            continue

        try:
            res = analyze_song(
                artist, title, paths, jukebox_dir,
                threshold=threshold, verbose=verbose
            )
        except Exception as exc:
            print(f"⚠️  [ERROR]     \"{title}\" by {artist}: skipping due to analysis error: {exc}", file=sys.stderr)
            if ambiguous_cache is not None:
                ambiguous_cache[key] = path_sig
            continue

        status = res["status"]

        if status == "already_in_jukebox":
            already_jukebox_count += 1
            if ambiguous_cache is not None:
                ambiguous_cache.pop(key, None)
            if not quiet:
                dur = res.get("duration", 0.0)
                print(f"🎵 [JUKEBOX]   \"{title}\" by {artist}: verified in jukebox ({dur:.1f}s, {res['raw_takes_count']} raw takes archived)")

        elif status == "ready_to_mint":
            mintable_count += 1
            t_start = res["trim_start"]
            t_end = res["trim_end"]
            orig_dur = res["duration"]
            new_dur = max(0.0, t_end - t_start)
            conf = res["confidence"]
            src_take = os.path.basename(res["primary_file"])
            ref_take = os.path.basename(res["compared_file"])
            q = res.get("primary_quality") or {}
            qual_str = f" [{q['profile']} {q['sample_rate']}Hz {q.get('channels', 0)}ch]" if q.get("sample_rate") else ""

            if not quiet or is_apply:
                print(f"✨ [MINTABLE]  \"{title}\" by {artist} ({res['raw_takes_count']} takes): "
                      f"trim [{t_start:.2f}s -> {t_end:.2f}s] (dur: {new_dur:.1f}s / raw: {orig_dur:.1f}s, "
                      f"conf: {conf:.2f}, source: {src_take}{qual_str} vs {ref_take})")

            if is_apply:
                comment_tag = f"trimmed=true;start={t_start:.3f};end={t_end:.3f};method=cross_correlation_divergence;conf={conf:.2f}"
                ok = execute_lossless_trim(
                    res["primary_file"], t_start, t_end,
                    out_path=res["canonical_m4a"], trim_comment=comment_tag
                )
                if ok:
                    write_jukebox_companion_txt(res["canonical_txt"], res, artist, title)
                    if ambiguous_cache is not None:
                        ambiguous_cache.pop(key, None)
                    minted_count += 1
                    print(f"    -> Successfully minted to {res['canonical_m4a']}")
                else:
                    print(f"    -> ERROR: ffmpeg remux failed for {res['canonical_m4a']}")

        elif status == "pending_second_airing":
            waiting_count += 1
            if not quiet:
                print(f"⏳ [WAITING]   \"{title}\" by {artist}: 1 take recorded, waiting for 2nd airing")

        elif status == "correlation_ambiguous":
            ambiguous_count += 1
            if ambiguous_cache is not None:
                ambiguous_cache[key] = path_sig
            if not quiet:
                conf = res.get("confidence", 0.0)
                print(f"⚠️  [AMBIGUOUS] \"{title}\" by {artist}: {res['raw_takes_count']} takes, but correlation did not meet threshold ({conf:.2f} < {threshold:.2f})")

    if not quiet:
        print("\n" + "=" * 65)
        print(f"Jukebox Builder Summary ({total_groups} unique songs inspected):")
        print(f"  Already Verified in Jukebox:   {already_jukebox_count}")
        if is_apply:
            print(f"  Successfully Minted Today:     {minted_count}")
        else:
            print(f"  Eligible / Ready to Mint:      {mintable_count} (run with --apply to mint)")
        print(f"  Waiting for 2nd Airing:        {waiting_count}")
        print(f"  Ambiguous (Need 3rd Airing):   {ambiguous_count}")
        print("=" * 65)

    return minted_count


def main():
    parser = argparse.ArgumentParser(description="NRSC5 Jukebox Builder (2-Airing Rule)")
    parser.add_argument("--recordings-dir", "--dir", default=RECORDINGS_DIR, help="Path to raw recordings directory")
    parser.add_argument("--jukebox-dir", default=JUKEBOX_DIR, help="Path to curated jukebox directory")
    parser.add_argument("--apply", action="store_true", help="Mint eligible high-confidence songs into the jukebox directory")
    parser.add_argument("--dry-run", action="store_true", help="Analyze and print boundary decisions without modifying disk")
    parser.add_argument("--watch", type=int, nargs="?", const=30, default=None, metavar="SECONDS",
                        help="Run continuously in background, polling for new airings every SECONDS (default: 30s)")
    parser.add_argument("--threshold", type=float, default=CONFIDENCE_THRESHOLD, help="Confidence threshold for correlation divergence (default: 0.85)")
    parser.add_argument("--artist", help="Target a specific artist name")
    parser.add_argument("--title", help="Target a specific song title")
    parser.add_argument("--song", help="Filter analysis to a specific song title or artist substring")
    parser.add_argument("--verbose", action="store_true", help="Print verbose correlation debug information")
    args = parser.parse_args()

    if args.watch is not None:
        interval = max(5, args.watch)
        watch_apply = not args.dry_run
        ambiguous_cache = {}
        print(
            f"[JUKEBOX BUILDER] Watch mode active ({'dry-run' if args.dry_run else 'apply'}): "
            f"polling {args.recordings_dir} every {interval}s."
        )
        print("Press Ctrl+C to stop.\n")
        try:
            while True:
                process_library(
                    args.recordings_dir, args.jukebox_dir, is_apply=watch_apply,
                    threshold=args.threshold, song_filter=args.song,
                    artist_filter=args.artist, title_filter=args.title,
                    verbose=args.verbose, quiet=not args.dry_run,
                    min_age_sec=5.0, ambiguous_cache=ambiguous_cache
                )
                time.sleep(interval)
        except KeyboardInterrupt:
            print("\n[JUKEBOX BUILDER] Watch mode stopped.")
        return

    # Default one-shot run (--dry-run always overrides --apply)
    is_apply = args.apply and not args.dry_run
    process_library(
        args.recordings_dir, args.jukebox_dir, is_apply=is_apply,
        threshold=args.threshold, song_filter=args.song,
        artist_filter=args.artist, title_filter=args.title,
        verbose=args.verbose, quiet=False
    )


if __name__ == "__main__":
    main()
