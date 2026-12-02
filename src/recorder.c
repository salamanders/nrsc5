/*
 * recorder.c - Stream recorder with DIRECT RECODE and automated song splitting
 */

#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <stdint.h>
#include <unistd.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <errno.h>
#include <pthread.h>
#include <dirent.h>
#include <signal.h>

#include "recorder.h"
#include "hdc2aac_remux.h"
#include "log.h"

/* ~21.533 packets/second in HD Radio (2048 samples / 44100 Hz per frame) */
#define DEFAULT_MIN_SONG_PACKETS 1292  /* 60 seconds */
#define LOT_CACHE_SIZE 8
#define MAX_PATH_LEN 1024
#define DEFAULT_PREROLL_SEC 15.0
#define DEFAULT_POSTROLL_SEC 15.0

typedef struct {
    unsigned int lot_id;
    char ext[8];        /* ".jpg" or ".png" */
    uint8_t *data;
    size_t size;
} lot_cache_entry_t;

typedef struct {
    uint8_t data[MAX_FRAME_BYTES + 7];
    size_t len;
    int has_sbr;
} preroll_frame_t;

typedef struct active_track {
    FILE *tmp_fp;
    char tmp_path[MAX_PATH_LEN * 2];
    char title[256];
    char artist[256];
    char album[256];
    int xhdr_lot;
    uint8_t *art_data;
    size_t art_size;
    char art_ext[8];

    unsigned long packets_preroll;
    unsigned long packets_body;
    unsigned long packets_postroll;
    int has_sbr;

    int is_postroll;
    size_t postroll_frames_remaining;

    struct active_track *next;
} active_track_t;

struct song_recorder {
    char base_dir[MAX_PATH_LEN];
    double split_delay_sec;
    double preroll_sec;
    double postroll_sec;
    unsigned int program;
    unsigned long min_song_packets;

    hdc2aac_remuxer_t *remuxer;

    /* Continuous pre-roll ring buffer */
    preroll_frame_t *preroll;
    size_t preroll_head;
    size_t preroll_count;
    size_t preroll_capacity;

    int has_seen_first_transition;
    int record_initial;
    char initial_skipped_title[256];
    char initial_skipped_artist[256];

    /* Active tracks linked list */
    active_track_t *tracks;

    /* Background remux worker tracking (joined on recorder_destroy) */
    pthread_mutex_t worker_mutex;
    pthread_cond_t worker_cond;
    int active_workers;

    /* Recent LOT image cache */
    lot_cache_entry_t lot_cache[LOT_CACHE_SIZE];
    int lot_cache_idx;

    /* Metrics */
    unsigned long total_songs_saved;
    unsigned long total_interstitials_discarded;
};

/* ------------------------------------------------------------------ */
/* Helpers: Directory creation & sanitization                         */

static int mkdir_p(const char *path)
{
    char tmp[MAX_PATH_LEN * 2];
    char *p = NULL;
    size_t len;

    snprintf(tmp, sizeof(tmp), "%s", path);
    len = strlen(tmp);
    if (len == 0) return 0;
    if (tmp[len - 1] == '/') tmp[len - 1] = '\0';

    for (p = tmp + 1; *p; p++) {
        if (*p == '/') {
            *p = '\0';
            mkdir(tmp, 0755);
            *p = '/';
        }
    }
    return mkdir(tmp, 0755);
}

static void sanitize_filename(char *dst, const char *src, size_t maxlen)
{
    size_t d = 0;
    if (!src) {
        strncpy(dst, "Unknown", maxlen);
        dst[maxlen - 1] = '\0';
        return;
    }

    /* Trim leading whitespace and separators */
    while (*src == ' ' || *src == '\t' || *src == '_' || *src == '.') src++;

    while (*src && d + 1 < maxlen) {
        unsigned char c = (unsigned char)*src++;
        /* Allow only alphanumeric and hyphens as-is; convert spaces, quotes, and all special characters to underscore */
        int is_safe = ((c >= 'a' && c <= 'z') ||
                       (c >= 'A' && c <= 'Z') ||
                       (c >= '0' && c <= '9') ||
                       c == '-');

        if (is_safe) {
            dst[d++] = (char)c;
        } else {
            /* Avoid consecutive underscores */
            if (d > 0 && dst[d - 1] != '_') {
                dst[d++] = '_';
            }
        }
    }

    /* Trim trailing underscores, spaces and dots */
    while (d > 0 && (dst[d - 1] == ' ' || dst[d - 1] == '.' || dst[d - 1] == '\t' || dst[d - 1] == '_'))
        d--;
    dst[d] = '\0';

    if (d == 0) {
        strncpy(dst, "Unknown", maxlen);
        dst[maxlen - 1] = '\0';
    }
}

/* ------------------------------------------------------------------ */
/* Raw Broadcast Destination Path: [song]_001.m4a -> [song]_002.m4a    */
/* (The unsuffixed [song].m4a is reserved for trimmed master tracks)  */

static void resolve_destination_paths(char *out_path, size_t maxlen,
                                      const char *dir, const char *title)
{
    int i;

    /* Raw broadcast captures always start at _001.m4a.
     * The plain unsuffixed [title].m4a name is reserved exclusively for
     * the finalized, high-confidence trimmed master track. */
    for (i = 1; i <= 999; i++) {
        snprintf(out_path, maxlen, "%s/%s_%03d.m4a", dir, title, i);
        if (access(out_path, F_OK) != 0) {
            return;
        }
    }

    snprintf(out_path, maxlen, "%s/%s_%lu.m4a", dir, title, (unsigned long)time(NULL));
}

/* ------------------------------------------------------------------ */
/* Track Lookup Helpers                                               */

static active_track_t *get_primary_track(song_recorder_t *rec)
{
    active_track_t *t = rec->tracks;
    while (t) {
        if (!t->is_postroll) return t;
        t = t->next;
    }
    return NULL;
}

/* ------------------------------------------------------------------ */
/* MP4 Explicit Backwards-Compatible HE-AAC Signaling (ISO 14496-3)   */
/*                                                                    */
/* ffmpeg's aac_adtstoasc writes a 2-byte AAC-LC AudioSpecificConfig  */
/* (13 90 stereo / 13 88 mono @ 22.05 kHz), relying on implicit SBR.  */
/* Appending the 3-byte syncExtension (56 E5 A0: sync=0x2B7, AOT=5    */
/* SBR, sbrPresentFlag=1, extSamplingFreqIdx=4 [44.1 kHz]) inside     */
/* moov/trak/mdia/minf/stbl/stsd/mp4a/esds gives explicit HE-AAC      */
/* signaling across strict players (Apple/CoreAudio, Sonos, car HUs)  */
/* with zero re-encoding.                                             */

static uint32_t mp4_rd_be32(const uint8_t *p)
{
    return ((uint32_t)p[0] << 24) | ((uint32_t)p[1] << 16) |
           ((uint32_t)p[2] << 8)  |  (uint32_t)p[3];
}

static uint64_t mp4_rd_be64(const uint8_t *p)
{
    return ((uint64_t)mp4_rd_be32(p) << 32) | (uint64_t)mp4_rd_be32(p + 4);
}

static void mp4_wr_be32(uint8_t *p, uint32_t v)
{
    p[0] = (uint8_t)((v >> 24) & 0xFF);
    p[1] = (uint8_t)((v >> 16) & 0xFF);
    p[2] = (uint8_t)((v >> 8)  & 0xFF);
    p[3] = (uint8_t)(v & 0xFF);
}

static int mp4_find_box(const uint8_t *buf, size_t start, size_t end,
                        const char type[4], size_t *out_off, size_t *out_size)
{
    size_t pos = start;
    while (pos + 8 <= end) {
        uint32_t sz = mp4_rd_be32(buf + pos);
        if (sz == 0) {
            sz = (uint32_t)(end - pos);
        }
        if (sz < 8 || (size_t)sz > end - pos)
            return -1;
        if (memcmp(buf + pos + 4, type, 4) == 0) {
            *out_off = pos;
            *out_size = (size_t)sz;
            return 0;
        }
        pos += (size_t)sz;
    }
    return -1;
}

/* Parse an ISO/IEC 14496-1 base descriptor header (tag + 1..4 byte size). */
static int mp4_read_descr(const uint8_t *buf, size_t end, size_t *pos,
                          uint8_t *tag, size_t *len_last_off, size_t *payload_len)
{
    size_t p = *pos;
    size_t len = 0;
    int i;

    if (p + 2 > end)
        return -1;

    *tag = buf[p++];
    for (i = 0; i < 4; i++) {
        uint8_t b;
        if (p >= end)
            return -1;
        b = buf[p++];
        len = (len << 7) | (size_t)(b & 0x7F);
        *len_last_off = p - 1;
        if ((b & 0x80) == 0)
            break;
    }
    if (i == 4 || len > end - p)
        return -1;

    *pos = p;
    *payload_len = len;
    return 0;
}

static int mp4_stream_copy(FILE *src, FILE *dst, uint64_t nbytes)
{
    uint8_t buf[65536];
    uint64_t rem = nbytes;
    while (rem > 0) {
        size_t chunk = (rem < sizeof(buf)) ? (size_t)rem : sizeof(buf);
        if (fread(buf, 1, chunk, src) != chunk)
            return -1;
        if (fwrite(buf, 1, chunk, dst) != chunk)
            return -1;
        rem -= chunk;
    }
    return 0;
}

/*
 * Returns 1 if explicit HE-AAC ASC was patched in, 0 if skipped/already
 * explicit, or -1 on error (original file is always left intact on failure).
 */
static int mp4_patch_explicit_heaac(const char *path)
{
    static const uint8_t sbr_ext[3] = { 0x56, 0xE5, 0xA0 };
    FILE *in = NULL;
    FILE *out = NULL;
    uint8_t *moov = NULL;
    char tmp_path[MAX_PATH_LEN * 4 + 64];
    int ret = 0;

    in = fopen(path, "rb");
    if (!in)
        return -1;

    if (fseeko(in, 0, SEEK_END) != 0)
        goto done;
    off_t fsize_off = ftello(in);
    if (fsize_off < 8 || fseeko(in, 0, SEEK_SET) != 0)
        goto done;
    uint64_t file_size = (uint64_t)fsize_off;

    /* Locate top-level mdat and moov boxes */
    uint64_t off = 0;
    uint64_t max_mdat_end = 0;
    uint64_t moov_off = 0;
    uint64_t moov_size = 0;
    int moov_found = 0;
    int moov_is_32bit = 0;

    while (off + 8 <= file_size) {
        uint8_t hdr[16];
        if (fseeko(in, (off_t)off, SEEK_SET) != 0 || fread(hdr, 1, 8, in) != 8)
            goto done;
        uint32_t sz32 = mp4_rd_be32(hdr);
        uint64_t sz = sz32;
        if (sz32 == 1) {
            if (off + 16 > file_size || fread(hdr + 8, 1, 8, in) != 8)
                goto done;
            sz = mp4_rd_be64(hdr + 8);
            if (sz < 16 || sz > file_size - off)
                goto done;
        } else if (sz32 == 0) {
            sz = file_size - off;
        } else if (sz < 8 || sz > file_size - off) {
            goto done;
        }

        if (memcmp(hdr + 4, "mdat", 4) == 0) {
            if (off + sz > max_mdat_end)
                max_mdat_end = off + sz;
        } else if (memcmp(hdr + 4, "moov", 4) == 0) {
            moov_off = off;
            moov_size = sz;
            moov_found = 1;
            moov_is_32bit = (sz32 >= 8);
        }
        off += sz;
    }

    /* Only patch when moov follows all mdat boxes so stco/co64 offsets stay valid */
    if (!moov_found || !moov_is_32bit || moov_size < 16 ||
        moov_size > (16u * 1024u * 1024u) || max_mdat_end > moov_off ||
        moov_size + 3 > 0xFFFFFFFFu) {
        goto done;
    }

    moov = malloc((size_t)moov_size);
    if (!moov) {
        ret = -1;
        goto done;
    }
    if (fseeko(in, (off_t)moov_off, SEEK_SET) != 0 ||
        fread(moov, 1, (size_t)moov_size, in) != (size_t)moov_size) {
        ret = -1;
        goto done;
    }

    /* Walk moov -> trak (skip non-audio tracks like cover art) -> ... -> esds */
    size_t trak_pos = 8;
    size_t insert_off = 0;
    size_t box_offs[8] = { 0 };
    size_t descr_len_offs[3] = { 0 };
    int found_asc = 0;

    while (trak_pos + 8 <= (size_t)moov_size) {
        uint32_t tsz = mp4_rd_be32(moov + trak_pos);
        if (tsz < 8 || (size_t)tsz > (size_t)moov_size - trak_pos)
            break;
        if (memcmp(moov + trak_pos + 4, "trak", 4) == 0) {
            size_t trak_end = trak_pos + (size_t)tsz;
            size_t mdia_off, mdia_sz, minf_off, minf_sz, stbl_off, stbl_sz;
            size_t stsd_off, stsd_sz, mp4a_off, mp4a_sz, esds_off, esds_sz;

            if (mp4_find_box(moov, trak_pos + 8, trak_end, "mdia", &mdia_off, &mdia_sz) == 0 &&
                mp4_find_box(moov, mdia_off + 8, mdia_off + mdia_sz, "minf", &minf_off, &minf_sz) == 0 &&
                mp4_find_box(moov, minf_off + 8, minf_off + minf_sz, "stbl", &stbl_off, &stbl_sz) == 0 &&
                mp4_find_box(moov, stbl_off + 8, stbl_off + stbl_sz, "stsd", &stsd_off, &stsd_sz) == 0 &&
                stsd_sz >= 16 &&
                mp4_find_box(moov, stsd_off + 16, stsd_off + stsd_sz, "mp4a", &mp4a_off, &mp4a_sz) == 0 &&
                mp4a_sz >= 36 &&
                mp4_find_box(moov, mp4a_off + 36, mp4a_off + mp4a_sz, "esds", &esds_off, &esds_sz) == 0 &&
                esds_sz >= 12) {

                size_t p = esds_off + 12;
                size_t esds_end = esds_off + esds_sz;
                uint8_t tag = 0;
                size_t es_len_off = 0, es_len = 0;
                size_t dcd_len_off = 0, dcd_len = 0;
                size_t dsi_len_off = 0, dsi_len = 0;

                if (mp4_read_descr(moov, esds_end, &p, &tag, &es_len_off, &es_len) == 0 &&
                    tag == 0x03 && es_len >= 3) {
                    size_t es_end = p + es_len;
                    uint8_t es_flags = moov[p + 2];
                    p += 3;
                    if (es_flags & 0x80) p += 2; /* streamDependenceFlag */
                    if ((es_flags & 0x40) && p < es_end) {
                        uint8_t url_len = moov[p++];
                        p += url_len;
                    }
                    if (es_flags & 0x20) p += 2; /* OCRstreamFlag */

                    if (p < es_end &&
                        mp4_read_descr(moov, es_end, &p, &tag, &dcd_len_off, &dcd_len) == 0 &&
                        tag == 0x04 && dcd_len >= 13 && moov[p] == 0x40) {
                        size_t dcd_end = p + dcd_len;
                        p += 13; /* DecoderConfigDescriptor fixed fields */

                        if (p < dcd_end &&
                            mp4_read_descr(moov, dcd_end, &p, &tag, &dsi_len_off, &dsi_len) == 0 &&
                            tag == 0x05 && dsi_len == 2 &&
                            moov[p] == 0x13 && (moov[p + 1] == 0x90 || moov[p + 1] == 0x88) &&
                            (moov[es_len_off]  & 0x7F) + 3 < 0x80 &&
                            (moov[dcd_len_off] & 0x7F) + 3 < 0x80 &&
                            (moov[dsi_len_off] & 0x7F) + 3 < 0x80) {

                            box_offs[0] = 0;        /* moov */
                            box_offs[1] = trak_pos;
                            box_offs[2] = mdia_off;
                            box_offs[3] = minf_off;
                            box_offs[4] = stbl_off;
                            box_offs[5] = stsd_off;
                            box_offs[6] = mp4a_off;
                            box_offs[7] = esds_off;
                            descr_len_offs[0] = es_len_off;
                            descr_len_offs[1] = dcd_len_off;
                            descr_len_offs[2] = dsi_len_off;
                            insert_off = p + 2;
                            found_asc = 1;
                            break;
                        }
                    }
                }
            }
        }
        trak_pos += (size_t)tsz;
    }

    if (!found_asc)
        goto done;

    for (int i = 0; i < 8; i++) {
        uint32_t cur_sz = mp4_rd_be32(moov + box_offs[i]);
        mp4_wr_be32(moov + box_offs[i], cur_sz + 3u);
    }
    for (int i = 0; i < 3; i++) {
        moov[descr_len_offs[i]] = (uint8_t)(moov[descr_len_offs[i]] + 3u);
    }

    snprintf(tmp_path, sizeof(tmp_path), "%s.heaac.tmp", path);
    out = fopen(tmp_path, "wb");
    if (!out) {
        ret = -1;
        goto done;
    }

    if (fseeko(in, 0, SEEK_SET) != 0 ||
        mp4_stream_copy(in, out, moov_off) != 0 ||
        fwrite(moov, 1, insert_off, out) != insert_off ||
        fwrite(sbr_ext, 1, sizeof(sbr_ext), out) != sizeof(sbr_ext) ||
        fwrite(moov + insert_off, 1, (size_t)moov_size - insert_off, out) != (size_t)moov_size - insert_off) {
        ret = -1;
        goto done;
    }

    uint64_t tail_off = moov_off + moov_size;
    if (tail_off < file_size) {
        if (fseeko(in, (off_t)tail_off, SEEK_SET) != 0 ||
            mp4_stream_copy(in, out, file_size - tail_off) != 0) {
            ret = -1;
            goto done;
        }
    }

    if (fclose(out) != 0) {
        out = NULL;
        unlink(tmp_path);
        ret = -1;
        goto done;
    }
    out = NULL;

    fclose(in);
    in = NULL;

    if (rename(tmp_path, path) != 0) {
        unlink(tmp_path);
        ret = -1;
        goto done;
    }

    ret = 1;

done:
    if (out) {
        fclose(out);
        unlink(tmp_path);
    }
    if (in) fclose(in);
    free(moov);
    return ret;
}

/* ------------------------------------------------------------------ */
/* Background Worker for Non-Blocking Remuxing                       */

typedef struct {
    song_recorder_t *rec; /* non-NULL only for async threads tracked by active_workers */
    char input_aac_path[MAX_PATH_LEN * 2];
    char tmp_art_path[MAX_PATH_LEN * 4];
    int has_art;
    int has_sbr;
    char tmp_mux_path[MAX_PATH_LEN * 4 + 32];
    char final_audio_path[MAX_PATH_LEN * 4];
    char title[256];
    char artist[256];
    char album[256];
    double duration_sec;
    unsigned long packets;
    double offset_front_sec;
    double offset_end_sec;
    double meta_duration_sec;
    unsigned long packets_preroll;
    unsigned long packets_body;
    unsigned long packets_postroll;
} remux_job_t;

static int run_ffmpeg_remux(const remux_job_t *job, int with_art, const char *out_path)
{
    char meta_title[512], meta_artist[512], meta_album[512];
    char meta_comment[256];
    char *argv[48];
    int argc = 0;

    argv[argc++] = "ffmpeg";
    argv[argc++] = "-y";
    argv[argc++] = "-v"; argv[argc++] = "error";
    argv[argc++] = "-i"; argv[argc++] = (char *)job->input_aac_path;
    if (with_art) {
        argv[argc++] = "-i"; argv[argc++] = (char *)job->tmp_art_path;
        argv[argc++] = "-map"; argv[argc++] = "0:a";
        argv[argc++] = "-map"; argv[argc++] = "1:v";
        argv[argc++] = "-c:a"; argv[argc++] = "copy";
        argv[argc++] = "-c:v"; argv[argc++] = "copy";
        argv[argc++] = "-disposition:v:0"; argv[argc++] = "attached_pic";
    } else {
        argv[argc++] = "-c:a"; argv[argc++] = "copy";
    }
    if (job->title[0]) {
        snprintf(meta_title, sizeof(meta_title), "title=%s", job->title);
        argv[argc++] = "-metadata"; argv[argc++] = meta_title;
    }
    if (job->artist[0]) {
        snprintf(meta_artist, sizeof(meta_artist), "artist=%s", job->artist);
        argv[argc++] = "-metadata"; argv[argc++] = meta_artist;
    }
    if (job->album[0]) {
        snprintf(meta_album, sizeof(meta_album), "album=%s", job->album);
        argv[argc++] = "-metadata"; argv[argc++] = meta_album;
    }

    /* Embedded boundary offsets inside M4A metadata */
    snprintf(meta_comment, sizeof(meta_comment),
             "comment=offset_front=%.3f;offset_end=%.3f;meta_duration=%.3f;total_duration=%.3f",
             job->offset_front_sec, job->offset_end_sec,
             job->meta_duration_sec, job->duration_sec);
    argv[argc++] = "-metadata"; argv[argc++] = meta_comment;

    argv[argc++] = (char *)out_path;
    argv[argc] = NULL;

    pid_t pid = fork();
    if (pid == 0) {
        execvp("ffmpeg", argv);
        _exit(127);
    }
    if (pid < 0)
        return 0;

    int status = 0;
    pid_t w;
    do {
        w = waitpid(pid, &status, 0);
    } while (w < 0 && errno == EINTR);

    return (w == pid && WIFEXITED(status) && WEXITSTATUS(status) == 0);
}

static void *remux_worker_thread(void *arg)
{
    remux_job_t *job = (remux_job_t *)arg;
    if (!job) return NULL;

    /* Remux into hidden temp M4A first so watchers never see partial or unpatched files */
    int embedded_art = job->has_art;
    int remux_ok = run_ffmpeg_remux(job, embedded_art, job->tmp_mux_path);

    struct stat st;
    int is_valid = (remux_ok && stat(job->tmp_mux_path, &st) == 0 && st.st_size > 1024);

    /* If cover art caused ffmpeg to fail, retry audio-only rather than losing the song */
    if (!is_valid && embedded_art) {
        unlink(job->tmp_mux_path);
        log_warn("[RECORDER] ffmpeg remux with cover art failed for \"%s\"; retrying audio-only", job->title);
        embedded_art = 0;
        remux_ok = run_ffmpeg_remux(job, 0, job->tmp_mux_path);
        is_valid = (remux_ok && stat(job->tmp_mux_path, &st) == 0 && st.st_size > 1024);
    }

    if (!is_valid) {
        unlink(job->tmp_mux_path);
        log_error("[RECORDER] Failed to finalize \"%s\": ffmpeg remux error or empty output (unlinked)", job->title);
    } else {
        int explicit_heaac = 0;
        if (job->has_sbr) {
            explicit_heaac = (mp4_patch_explicit_heaac(job->tmp_mux_path) == 1);
            if (!explicit_heaac) {
                log_warn("[RECORDER] Could not patch explicit HE-AAC signaling on \"%s\" (keeping implicit SBR)", job->title);
            }
        }

        /* Write companion info text file before atomically publishing the final M4A */
        char txt_path[MAX_PATH_LEN * 4];
        strncpy(txt_path, job->final_audio_path, sizeof(txt_path) - 1);
        txt_path[sizeof(txt_path) - 1] = '\0';
        char *dot = strrchr(txt_path, '.');
        if (dot) strcpy(dot, ".txt");
        else strncat(txt_path, ".txt", sizeof(txt_path) - strlen(txt_path) - 1);

        FILE *txt_fp = fopen(txt_path, "w");
        if (txt_fp) {
            fprintf(txt_fp, "title: %s\n", job->title);
            fprintf(txt_fp, "artist: %s\n", job->artist);
            fprintf(txt_fp, "album: %s\n", job->album[0] ? job->album : "");
            fprintf(txt_fp, "sbr_signaling: %s\n",
                    !job->has_sbr ? "aac_lc" : (explicit_heaac ? "explicit_he_aac" : "implicit_he_aac"));
            fprintf(txt_fp, "offset_front_sec: %.3f\n", job->offset_front_sec);
            fprintf(txt_fp, "offset_end_sec: %.3f\n", job->offset_end_sec);
            fprintf(txt_fp, "meta_duration_sec: %.3f\n", job->meta_duration_sec);
            fprintf(txt_fp, "total_duration_sec: %.3f\n", job->duration_sec);
            fprintf(txt_fp, "preroll_packets: %lu\n", job->packets_preroll);
            fprintf(txt_fp, "song_packets: %lu\n", job->packets_body);
            fprintf(txt_fp, "postroll_packets: %lu\n", job->packets_postroll);
            fprintf(txt_fp, "total_packets: %lu\n", job->packets);
            fclose(txt_fp);
        }

        if (rename(job->tmp_mux_path, job->final_audio_path) != 0) {
            log_error("[RECORDER] Failed to publish \"%s\" -> %s: %s",
                      job->title, job->final_audio_path, strerror(errno));
            unlink(job->tmp_mux_path);
            unlink(txt_path);
        } else {
            unsigned int mins = (unsigned int)(job->duration_sec / 60);
            unsigned int secs = (unsigned int)(job->duration_sec) % 60;
            log_info("[RECORDER] Saved: \"%s\" by \"%s\"%s%s%s (%u:%02u, %lu packets%s%s, offsets: front=%.2fs, end=%.2fs) -> %s",
                     job->title, job->artist,
                     job->album[0] ? " (Album: \"" : "",
                     job->album[0] ? job->album : "",
                     job->album[0] ? "\")" : "",
                     mins, secs, job->packets,
                     explicit_heaac ? ", HE-AAC explicit" : (job->has_sbr ? ", HE-AAC implicit" : ""),
                     embedded_art ? ", embedded art" : "",
                     job->offset_front_sec, job->offset_end_sec,
                     job->final_audio_path);
        }
    }

    /* Clean up temporary staging files */
    if (job->has_art) {
        unlink(job->tmp_art_path);
    }
    unlink(job->input_aac_path);

    song_recorder_t *rec = job->rec;
    free(job);

    if (rec) {
        pthread_mutex_lock(&rec->worker_mutex);
        rec->active_workers--;
        if (rec->active_workers <= 0) {
            pthread_cond_broadcast(&rec->worker_cond);
        }
        pthread_mutex_unlock(&rec->worker_mutex);
    }
    return NULL;
}

static unsigned long g_song_seq = 0;

/* ------------------------------------------------------------------ */
/* Song Lifecycle: Finalize & Open                                    */

static void finalize_track(song_recorder_t *rec, active_track_t *track, int synchronous)
{
    if (!track->tmp_fp) return;

    fclose(track->tmp_fp);
    track->tmp_fp = NULL;

    unsigned long total_packets = track->packets_preroll + track->packets_body + track->packets_postroll;
    double duration_sec = total_packets * 0.0464399;
    double offset_front_sec = track->packets_preroll * 0.0464399;
    double offset_end_sec = track->packets_postroll * 0.0464399;
    double meta_duration_sec = track->packets_body * 0.0464399;

    int has_valid_metadata = (track->title[0] != '\0' &&
                              track->artist[0] != '\0' &&
                              strcmp(track->title, "Unknown") != 0);

    if (track->packets_body >= rec->min_song_packets && has_valid_metadata) {
        char artist_dir[MAX_PATH_LEN * 2];
        char final_audio[MAX_PATH_LEN * 4];
        char clean_artist[256];
        char clean_title[256];

        sanitize_filename(clean_artist, track->artist, sizeof(clean_artist));
        sanitize_filename(clean_title, track->title, sizeof(clean_title));

        snprintf(artist_dir, sizeof(artist_dir), "%s/%s", rec->base_dir, clean_artist);
        mkdir_p(artist_dir);

        resolve_destination_paths(final_audio, sizeof(final_audio),
                                  artist_dir, clean_title);

        /* Stage cover art for ffmpeg embedding if available */
        char tmp_art_path[MAX_PATH_LEN * 4];
        int has_art = 0;
        if (track->art_data && track->art_size > 0) {
            snprintf(tmp_art_path, sizeof(tmp_art_path), "%s/.tmp_art_%d_%lu_%lu%s",
                     artist_dir, (int)getpid(), (unsigned long)time(NULL), ++g_song_seq, track->art_ext);
            FILE *art_fp = fopen(tmp_art_path, "wb");
            if (art_fp) {
                if (fwrite(track->art_data, 1, track->art_size, art_fp) == track->art_size &&
                    fclose(art_fp) == 0) {
                    has_art = 1;
                } else {
                    unlink(tmp_art_path);
                }
            }
        }

        /* Rename active temporary recording to an isolated staging file for background worker */
        char staging_aac[MAX_PATH_LEN * 2];
        snprintf(staging_aac, sizeof(staging_aac), "%s/.staging_%d_%lu_%lu.aac",
                 rec->base_dir, (int)getpid(), (unsigned long)time(NULL), ++g_song_seq);
        if (rename(track->tmp_path, staging_aac) != 0) {
            snprintf(staging_aac, sizeof(staging_aac), "%s", track->tmp_path);
        }

        remux_job_t *job = calloc(1, sizeof(*job));
        if (job) {
            snprintf(job->input_aac_path, sizeof(job->input_aac_path), "%s", staging_aac);
            snprintf(job->tmp_mux_path, sizeof(job->tmp_mux_path), "%s/.tmp_mux_%d_%lu_%lu.m4a",
                     artist_dir, (int)getpid(), (unsigned long)time(NULL), ++g_song_seq);
            snprintf(job->final_audio_path, sizeof(job->final_audio_path), "%s", final_audio);
            job->has_art = has_art;
            job->has_sbr = track->has_sbr;
            if (has_art) {
                snprintf(job->tmp_art_path, sizeof(job->tmp_art_path), "%s", tmp_art_path);
            }
            snprintf(job->title, sizeof(job->title), "%s", track->title);
            snprintf(job->artist, sizeof(job->artist), "%s", track->artist);
            snprintf(job->album, sizeof(job->album), "%s", track->album);
            job->duration_sec = duration_sec;
            job->packets = total_packets;
            job->offset_front_sec = offset_front_sec;
            job->offset_end_sec = offset_end_sec;
            job->meta_duration_sec = meta_duration_sec;
            job->packets_preroll = track->packets_preroll;
            job->packets_body = track->packets_body;
            job->packets_postroll = track->packets_postroll;

            if (synchronous) {
                job->rec = NULL;
                remux_worker_thread(job);
            } else {
                /* Launch tracked detached background packaging worker */
                pthread_t tid;
                pthread_attr_t attr;
                pthread_attr_init(&attr);
                pthread_attr_setdetachstate(&attr, PTHREAD_CREATE_DETACHED);

                job->rec = rec;
                pthread_mutex_lock(&rec->worker_mutex);
                rec->active_workers++;
                pthread_mutex_unlock(&rec->worker_mutex);

                if (pthread_create(&tid, &attr, remux_worker_thread, job) != 0) {
                    pthread_mutex_lock(&rec->worker_mutex);
                    rec->active_workers--;
                    pthread_mutex_unlock(&rec->worker_mutex);
                    job->rec = NULL;
                    log_error("[RECORDER] Failed to spawn background remux thread for \"%s\", executing synchronously", track->title);
                    remux_worker_thread(job);
                }
                pthread_attr_destroy(&attr);
            }
            rec->total_songs_saved++;
        } else {
            log_error("[RECORDER] Out of memory allocating remux job for \"%s\"", track->title);
            if (has_art) unlink(tmp_art_path);
            unlink(staging_aac);
        }
    } else {
        unlink(track->tmp_path);
        log_info("[RECORDER] Discarded non-song/interstitial: \"%s - %s\" (body %.1fs < %lus)",
                 track->artist, track->title, meta_duration_sec,
                 (unsigned long)(rec->min_song_packets * 0.0464399));
        rec->total_interstitials_discarded++;
    }

    if (track->art_data) {
        free(track->art_data);
        track->art_data = NULL;
        track->art_size = 0;
    }
}

static void start_new_song(song_recorder_t *rec, const char *title, const char *artist, const char *album, int xhdr_lot)
{
    /* If an active non-postroll track is running, transition it to post-roll or finalize & unlink immediately */
    active_track_t **cur_ptr = &rec->tracks;
    while (*cur_ptr && (*cur_ptr)->is_postroll) {
        cur_ptr = &(*cur_ptr)->next;
    }
    if (*cur_ptr) {
        active_track_t *cur = *cur_ptr;
        if (rec->postroll_sec > 0.0) {
            cur->is_postroll = 1;
            cur->postroll_frames_remaining = (size_t)(rec->postroll_sec * 21.533 + 0.5);
            log_info("[RECORDER] Track \"%s\" entered post-roll (%.2fs, %zu frames)",
                     cur->title, rec->postroll_sec, cur->postroll_frames_remaining);
        } else {
            *cur_ptr = cur->next;
            finalize_track(rec, cur, 0);
            free(cur);
        }
    }

    /* Allocate new active track */
    active_track_t *new_track = calloc(1, sizeof(active_track_t));
    if (!new_track) {
        log_error("[RECORDER] Failed to allocate active track for \"%s\"", title ? title : "");
        return;
    }

    strncpy(new_track->title, title ? title : "", sizeof(new_track->title) - 1);
    strncpy(new_track->artist, artist ? artist : "", sizeof(new_track->artist) - 1);
    strncpy(new_track->album, album ? album : "", sizeof(new_track->album) - 1);
    new_track->xhdr_lot = xhdr_lot;

    /* Check LOT cache for matching cover art */
    if (xhdr_lot >= 0) {
        for (int i = 0; i < LOT_CACHE_SIZE; i++) {
            if (rec->lot_cache[i].data && (int)rec->lot_cache[i].lot_id == xhdr_lot) {
                new_track->art_data = malloc(rec->lot_cache[i].size);
                if (new_track->art_data) {
                    memcpy(new_track->art_data, rec->lot_cache[i].data, rec->lot_cache[i].size);
                    new_track->art_size = rec->lot_cache[i].size;
                    strncpy(new_track->art_ext, rec->lot_cache[i].ext, sizeof(new_track->art_ext) - 1);
                }
                break;
            }
        }
    }

    snprintf(new_track->tmp_path, sizeof(new_track->tmp_path), "%s/.tmp_rec_%d_%lu_%lu.aac",
             rec->base_dir, (int)getpid(), (unsigned long)time(NULL), ++g_song_seq);
    new_track->tmp_fp = fopen(new_track->tmp_path, "wb");
    if (!new_track->tmp_fp) {
        log_error("[RECORDER] Failed to create staging file %s: %s", new_track->tmp_path, strerror(errno));
        if (new_track->art_data) free(new_track->art_data);
        free(new_track);
        return;
    }

    /* Prepend continuous pre-roll buffer */
    if (rec->preroll && rec->preroll_count > 0 && rec->preroll_capacity > 0) {
        size_t start_idx = (rec->preroll_count < rec->preroll_capacity) ? 0 : rec->preroll_head;
        for (size_t i = 0; i < rec->preroll_count; i++) {
            size_t idx = (start_idx + i) % rec->preroll_capacity;
            preroll_frame_t *frame = &rec->preroll[idx];
            if (frame->len > 0) {
                fwrite(frame->data, 1, frame->len, new_track->tmp_fp);
                new_track->packets_preroll++;
                if (frame->has_sbr)
                    new_track->has_sbr = 1;
            }
        }
        log_info("[RECORDER] Prepended %lu pre-roll frames (%.2fs) to \"%s\"",
                 new_track->packets_preroll, new_track->packets_preroll * 0.0464399, new_track->title);
    }

    /* Insert at head of tracks list */
    new_track->next = rec->tracks;
    rec->tracks = new_track;

    log_info("[RECORDER] Now recording: \"%s\" by \"%s\"%s%s%s (XHDR LOT: %d)",
             new_track->title, new_track->artist,
             new_track->album[0] ? " (Album: \"" : "",
             new_track->album[0] ? new_track->album : "",
             new_track->album[0] ? "\")" : "",
             new_track->xhdr_lot);
}

static int is_orphan_temp_file(const char *name)
{
    const char *p = NULL;
    if (strncmp(name, ".tmp_rec_", 9) == 0) p = name + 9;
    else if (strncmp(name, ".tmp_art_", 9) == 0) p = name + 9;
    else if (strncmp(name, ".tmp_mux_", 9) == 0) p = name + 9;
    else if (strncmp(name, ".staging_", 9) == 0) p = name + 9;
    else if (strncmp(name, ".tmp_", 5) == 0) p = name + 5;
    else return 0;

    char *end = NULL;
    long pid = strtol(p, &end, 10);
    if (end != p && *end == '_' && pid > 0) {
        if (kill((pid_t)pid, 0) == 0 || errno == EPERM) {
            /* Owning process is still alive (e.g., sibling HD1/HD2 recorder) */
            return 0;
        }
    }
    return 1;
}

static void attach_cached_lot_art(song_recorder_t *rec, active_track_t *track, int xhdr_lot)
{
    if (!rec || !track || xhdr_lot < 0)
        return;

    if (track->xhdr_lot < 0 || (!track->art_data && track->xhdr_lot != xhdr_lot)) {
        track->xhdr_lot = xhdr_lot;
        if (!track->art_data) {
            for (int i = 0; i < LOT_CACHE_SIZE; i++) {
                if (rec->lot_cache[i].data && (int)rec->lot_cache[i].lot_id == xhdr_lot) {
                    track->art_data = malloc(rec->lot_cache[i].size);
                    if (track->art_data) {
                        memcpy(track->art_data, rec->lot_cache[i].data, rec->lot_cache[i].size);
                        track->art_size = rec->lot_cache[i].size;
                        strncpy(track->art_ext, rec->lot_cache[i].ext, sizeof(track->art_ext) - 1);
                        track->art_ext[sizeof(track->art_ext) - 1] = '\0';
                        log_info("[RECORDER] Matched cached cover art for \"%s\" (LOT %u, %zu bytes %s)",
                                 track->title, (unsigned int)xhdr_lot, track->art_size, track->art_ext);
                    }
                    break;
                }
            }
        }
    }
}

/* ------------------------------------------------------------------ */
/* Public API                                                         */

song_recorder_t *recorder_create(const char *base_dir, double split_delay_sec, unsigned int program, double preroll_sec, double postroll_sec)
{
    /* Require ffmpeg for M4A packaging */
    if (system("ffmpeg -version > /dev/null 2>&1") != 0) {
        log_error("[RECORDER] ffmpeg is required for stream recording but was not found in PATH");
        exit(1);
    }

    song_recorder_t *rec = calloc(1, sizeof(*rec));
    if (!rec) return NULL;

    pthread_mutex_init(&rec->worker_mutex, NULL);
    pthread_cond_init(&rec->worker_cond, NULL);

    strncpy(rec->base_dir, base_dir, sizeof(rec->base_dir) - 1);
    rec->split_delay_sec = split_delay_sec;
    rec->program = program;

    rec->preroll_sec = (preroll_sec < 0.0) ? DEFAULT_PREROLL_SEC : preroll_sec;
    const char *preroll_env = getenv("NRSC5_RECORDER_PREROLL");
    if (preroll_env) {
        rec->preroll_sec = atof(preroll_env);
    }
    if (rec->preroll_sec < 0.0) rec->preroll_sec = 0.0;

    rec->postroll_sec = (postroll_sec < 0.0) ? DEFAULT_POSTROLL_SEC : postroll_sec;
    const char *postroll_env = getenv("NRSC5_RECORDER_POSTROLL");
    if (postroll_env) {
        rec->postroll_sec = atof(postroll_env);
    }
    if (rec->postroll_sec < 0.0) rec->postroll_sec = 0.0;

    /* ~21.533 frames per second (2048 samples / 44100 Hz per frame) */
    rec->preroll_capacity = (size_t)(rec->preroll_sec * 21.533 + 0.5);
    if (rec->preroll_capacity > 0) {
        rec->preroll = calloc(rec->preroll_capacity, sizeof(preroll_frame_t));
    }
    rec->preroll_head = 0;
    rec->preroll_count = 0;

    /* Check for test override of minimum duration */
    const char *min_pkt_env = getenv("NRSC5_RECORDER_MIN_PACKETS");
    if (min_pkt_env && atoi(min_pkt_env) >= 0) {
        rec->min_song_packets = (unsigned long)atoi(min_pkt_env);
    } else {
        rec->min_song_packets = DEFAULT_MIN_SONG_PACKETS;
    }

    const char *record_init_env = getenv("NRSC5_RECORD_INITIAL");
    if (record_init_env && atoi(record_init_env) != 0) {
        rec->record_initial = 1;
    }

    mkdir_p(rec->base_dir);

    /* Clean up dangling temp/staging files from dead prior processes (skip live sibling PIDs) */
    DIR *d = opendir(rec->base_dir);
    if (d) {
        struct dirent *de;
        while ((de = readdir(d)) != NULL) {
            if (is_orphan_temp_file(de->d_name)) {
                char orphan[MAX_PATH_LEN * 2];
                snprintf(orphan, sizeof(orphan), "%s/%s", rec->base_dir, de->d_name);
                unlink(orphan);
            }
        }
        closedir(d);
    }

    rec->remuxer = hdc2aac_remuxer_create();
    if (!rec->remuxer) {
        pthread_cond_destroy(&rec->worker_cond);
        pthread_mutex_destroy(&rec->worker_mutex);
        if (rec->preroll) free(rec->preroll);
        free(rec);
        return NULL;
    }

    log_info("[RECORDER] Initialized: target folder \"%s\", program %u, min duration %lus, pre-roll %.2fs (%zu frames), post-roll %.2fs",
             rec->base_dir, rec->program, (unsigned long)(rec->min_song_packets * 0.0464399),
             rec->preroll_sec, rec->preroll_capacity, rec->postroll_sec);

    return rec;
}

void recorder_destroy(song_recorder_t *rec, int clean_shutdown)
{
    if (!rec) return;

    active_track_t *t = rec->tracks;
    while (t) {
        active_track_t *next = t->next;
        if (t->tmp_fp) {
            /* Always finalize tracks already in post-roll (song body completed before shutdown) */
            if (clean_shutdown || t->is_postroll) {
                finalize_track(rec, t, 1);
            } else {
                fclose(t->tmp_fp);
                t->tmp_fp = NULL;
                unlink(t->tmp_path);
                log_info("[RECORDER] Discarded incomplete track on exit: \"%s\"", t->title);
                if (t->art_data) free(t->art_data);
            }
        }
        free(t);
        t = next;
    }
    rec->tracks = NULL;

    /* Wait for any background ffmpeg remux workers to finish before exiting */
    pthread_mutex_lock(&rec->worker_mutex);
    while (rec->active_workers > 0) {
        pthread_cond_wait(&rec->worker_cond, &rec->worker_mutex);
    }
    pthread_mutex_unlock(&rec->worker_mutex);

    pthread_cond_destroy(&rec->worker_cond);
    pthread_mutex_destroy(&rec->worker_mutex);

    if (rec->preroll) {
        free(rec->preroll);
    }

    for (int i = 0; i < LOT_CACHE_SIZE; i++) {
        if (rec->lot_cache[i].data) {
            free(rec->lot_cache[i].data);
        }
    }

    if (rec->remuxer) {
        hdc2aac_remuxer_destroy(rec->remuxer);
    }

    log_info("[RECORDER] Shutdown complete: %lu songs saved, %lu interstitials filtered",
             rec->total_songs_saved, rec->total_interstitials_discarded);

    free(rec);
}

void recorder_on_lost_sync(song_recorder_t *rec)
{
    if (!rec) return;

    /* Flush stale pre-roll audio so post-dropout tracks never splice old audio */
    rec->preroll_head = 0;
    rec->preroll_count = 0;

    /* Finalize any tracks already in post-roll immediately */
    active_track_t **curr_ptr = &rec->tracks;
    while (*curr_ptr) {
        active_track_t *track = *curr_ptr;
        if (track->is_postroll) {
            finalize_track(rec, track, 0);
            *curr_ptr = track->next;
            free(track);
            continue;
        }
        curr_ptr = &(*curr_ptr)->next;
    }
}

void recorder_on_hdc(song_recorder_t *rec, unsigned int program, const uint8_t *data, size_t len, uint32_t flags)
{
    uint8_t aac_buf[MAX_FRAME_BYTES + 7];
    size_t aac_len;

    if (!rec || rec->program != program || !data || len == 0)
        return;

    /* Skip corrupted frames */
    if (flags & 1) return;

    aac_len = hdc2aac_remux_frame(rec->remuxer, data, len, aac_buf, sizeof(aac_buf));
    if (aac_len == 0)
        return;

    int frame_has_sbr = hdc2aac_remux_last_had_sbr(rec->remuxer);

    /* Feed frame to all currently active tracks */
    active_track_t **curr_ptr = &rec->tracks;
    while (*curr_ptr) {
        active_track_t *track = *curr_ptr;
        if (track->tmp_fp) {
            fwrite(aac_buf, 1, aac_len, track->tmp_fp);
            if (frame_has_sbr)
                track->has_sbr = 1;
            if (track->is_postroll) {
                track->packets_postroll++;
                if (track->postroll_frames_remaining > 0) {
                    track->postroll_frames_remaining--;
                }
                if (track->postroll_frames_remaining == 0) {
                    /* Finalize track and unlink from active list */
                    finalize_track(rec, track, 0);
                    *curr_ptr = track->next;
                    free(track);
                    continue;
                }
            } else {
                track->packets_body++;
            }
        }
        curr_ptr = &(*curr_ptr)->next;
    }

    /* Store frame into rolling pre-roll ring buffer */
    if (rec->preroll && rec->preroll_capacity > 0) {
        preroll_frame_t *slot = &rec->preroll[rec->preroll_head];
        memcpy(slot->data, aac_buf, aac_len);
        slot->len = aac_len;
        slot->has_sbr = frame_has_sbr;
        rec->preroll_head = (rec->preroll_head + 1) % rec->preroll_capacity;
        if (rec->preroll_count < rec->preroll_capacity) {
            rec->preroll_count++;
        }
    }
}

void recorder_on_id3(song_recorder_t *rec, unsigned int program, const char *title, const char *artist, const char *album, int xhdr_lot)
{
    if (!rec || rec->program != program)
        return;

    const char *new_title = title ? title : "";
    const char *new_artist = artist ? artist : "";
    const char *new_album = album ? album : "";

    active_track_t *cur = get_primary_track(rec);

    /* Ignore empty / XHDR-only / COMR-only ID3 events without splitting the active song */
    if (new_title[0] == '\0' && new_artist[0] == '\0') {
        if (cur && xhdr_lot >= 0) {
            attach_cached_lot_art(rec, cur, xhdr_lot);
        }
        return;
    }

    /* Ignore identical repeated ID3 tags, but update album / LOT ID if newly provided */
    if (rec->has_seen_first_transition && cur &&
        strncmp(cur->title, new_title, sizeof(cur->title) - 1) == 0 &&
        strncmp(cur->artist, new_artist, sizeof(cur->artist) - 1) == 0) {

        if (cur->album[0] == '\0' && new_album[0] != '\0') {
            strncpy(cur->album, new_album, sizeof(cur->album) - 1);
            cur->album[sizeof(cur->album) - 1] = '\0';
            log_info("[RECORDER] Updated album for \"%s\": \"%s\"", cur->title, cur->album);
        }

        attach_cached_lot_art(rec, cur, xhdr_lot);
        return;
    }

    /* Metadata transition occurred */
    if (!rec->has_seen_first_transition) {
        rec->has_seen_first_transition = 1;
        if (rec->record_initial) {
            start_new_song(rec, new_title, new_artist, new_album, xhdr_lot);
        } else {
            strncpy(rec->initial_skipped_title, new_title, sizeof(rec->initial_skipped_title) - 1);
            rec->initial_skipped_title[sizeof(rec->initial_skipped_title) - 1] = '\0';
            strncpy(rec->initial_skipped_artist, new_artist, sizeof(rec->initial_skipped_artist) - 1);
            rec->initial_skipped_artist[sizeof(rec->initial_skipped_artist) - 1] = '\0';
            log_info("[RECORDER] In-progress track detected: \"%s\" by \"%s\" (discarding partial track until next song)",
                     new_title, new_artist);
        }
    } else {
        /* Still receiving repeated ID3 packets for the skipped initial partial song? */
        if (!cur && !rec->record_initial &&
            (rec->initial_skipped_title[0] != '\0' || rec->initial_skipped_artist[0] != '\0') &&
            strncmp(rec->initial_skipped_title, new_title, sizeof(rec->initial_skipped_title) - 1) == 0 &&
            strncmp(rec->initial_skipped_artist, new_artist, sizeof(rec->initial_skipped_artist) - 1) == 0) {
            return;
        }
        rec->initial_skipped_title[0] = '\0';
        rec->initial_skipped_artist[0] = '\0';
        start_new_song(rec, new_title, new_artist, new_album, xhdr_lot);
    }
}

void recorder_on_lot(song_recorder_t *rec, unsigned int lot_id, const char *mime, const char *name, const uint8_t *data, size_t size)
{
    (void)mime;
    (void)name;
    const char *ext = ".jpg";

    if (!rec || !data || size < 4) return;

    /* Detect PNG vs JPEG */
    if (data[0] == 0x89 && data[1] == 'P' && data[2] == 'N' && data[3] == 'G') {
        ext = ".png";
    } else if (data[0] == 0xFF && data[1] == 0xD8) {
        ext = ".jpg";
    } else {
        /* Not an image */
        return;
    }

    /* Store in rotating cache */
    lot_cache_entry_t *entry = &rec->lot_cache[rec->lot_cache_idx];
    if (entry->data) free(entry->data);
    entry->data = malloc(size);
    if (entry->data) {
        memcpy(entry->data, data, size);
        entry->size = size;
        entry->lot_id = lot_id;
        strncpy(entry->ext, ext, sizeof(entry->ext));
        rec->lot_cache_idx = (rec->lot_cache_idx + 1) % LOT_CACHE_SIZE;
    }

    /* If matching any active track, associate immediately */
    for (active_track_t *t = rec->tracks; t; t = t->next) {
        if (t->tmp_fp && (int)lot_id == t->xhdr_lot && !t->art_data) {
            t->art_data = malloc(size);
            if (t->art_data) {
                memcpy(t->art_data, data, size);
                t->art_size = size;
                strncpy(t->art_ext, ext, sizeof(t->art_ext) - 1);
                t->art_ext[sizeof(t->art_ext) - 1] = '\0';
                log_info("[RECORDER] Received cover art for \"%s\" (LOT %u, %zu bytes %s)",
                         t->title, lot_id, size, ext);
            }
        }
    }
}
