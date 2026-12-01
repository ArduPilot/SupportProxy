/*
  Combined Matroska stream. See videomux.h.
 */
#include "videomux.h"
#include "videortsp.h"

#include <errno.h>
#include <fcntl.h>
#include <signal.h>
#include <stdio.h>
#include <string.h>
#include <sys/epoll.h>
#include <sys/wait.h>
#include <unistd.h>

#include <openssl/rand.h>

#include <algorithm>

namespace {

enum : uint32_t {
    ID_EBML = 0x1A45DFA3,
    ID_SEGMENT = 0x18538067,
    ID_INFO = 0x1549A966,
    ID_TRACKS = 0x1654AE6B,
    ID_CLUSTER = 0x1F43B675,
    ID_TIMESTAMP = 0xE7,
    ID_SIMPLEBLOCK = 0xA3,
    ID_BLOCKGROUP = 0xA0,
    ID_BLOCK = 0xA1,
    ID_REFERENCE = 0xFB,
    ID_TRACKENTRY = 0xAE,
    ID_TRACKNUMBER = 0xD7,
    ID_TRACKUID = 0x73C5,
    ID_TRACKTYPE = 0x83,
    ID_CODECID = 0x86,
    ID_TIMESTAMPSCALE = 0x2AD7B1,
    ID_DEFAULTDURATION = 0x23E383,
    ID_CRC32 = 0xBF,
    ID_VOID = 0xEC,
};

// 1 with the header decoded, 0 if more bytes are needed, -1 if malformed
int ebml_head(const uint8_t *p, size_t n, uint32_t &id, uint64_t &size,
              size_t &header, bool &unknown)
{
    if (n == 0) {
        return 0;
    }
    if (p[0] == 0) {
        return -1;
    }
    size_t a = 1;
    for (uint8_t mask = 0x80; !(p[0] & mask); mask >>= 1) {
        a++;
    }
    if (a > 4) {
        return -1;
    }
    if (n < a + 1) {
        return 0;
    }
    id = 0;
    for (size_t i = 0; i < a; i++) {
        id = (id << 8) | p[i];
    }
    if (p[a] == 0) {
        return -1;
    }
    size_t b = 1;
    uint8_t mask = 0x80;
    for (; !(p[a] & mask); mask >>= 1) {
        b++;
    }
    if (n < a + b) {
        return 0;
    }
    size = p[a] & (mask - 1);
    for (size_t i = 1; i < b; i++) {
        size = (size << 8) | p[a + i];
    }
    unknown = size == (uint64_t(1) << (7 * b)) - 1;
    header = a + b;
    return 1;
}

// A child wholly inside [p, p+n). False at the end or on a bad child.
struct Child {
    uint32_t id;
    const uint8_t *data;
    size_t size;
    const uint8_t *whole;
    size_t whole_size;
};

bool next_child(const uint8_t *&p, size_t &n, Child &c, bool &bad)
{
    if (n == 0) {
        return false;
    }
    uint64_t size = 0;
    size_t header = 0;
    bool unknown = false;
    if (ebml_head(p, n, c.id, size, header, unknown) != 1 || unknown
        || size > n - header) {
        bad = true;
        return false;
    }
    c.whole = p;
    c.whole_size = header + size_t(size);
    c.data = p + header;
    c.size = size_t(size);
    p += c.whole_size;
    n -= c.whole_size;
    return true;
}

bool read_uint(const Child &c, uint64_t &v)
{
    if (c.size == 0 || c.size > 8) {
        return false;
    }
    v = 0;
    for (size_t i = 0; i < c.size; i++) {
        v = (v << 8) | c.data[i];
    }
    return true;
}

void put_id(std::string &out, uint32_t id)
{
    bool started = false;
    for (int shift = 24; shift >= 0; shift -= 8) {
        const uint8_t byte = uint8_t(id >> shift);
        if (byte || started) {
            out.push_back(char(byte));
            started = true;
        }
    }
}

// sizes here are far below 2^28
void put_size(std::string &out, size_t size)
{
    out.push_back(char(0x10 | ((size >> 24) & 0x0f)));
    out.push_back(char(size >> 16));
    out.push_back(char(size >> 8));
    out.push_back(char(size));
}

void put_element(std::string &out, uint32_t id, const std::string &body)
{
    put_id(out, id);
    put_size(out, body.size());
    out += body;
}

void put_uint(std::string &out, uint32_t id, uint64_t v)
{
    std::string body;
    bool started = false;
    for (int shift = 56; shift >= 0; shift -= 8) {
        const uint8_t byte = uint8_t(v >> shift);
        if (byte || started || shift == 0) {
            body.push_back(char(byte));
            started = true;
        }
    }
    put_element(out, id, body);
}

// Compare TrackEntry fields by ID and value, including nested Video and
// BlockAdditionMapping fields. Keep opaque codec and extension bytes exact.
bool track_format(const uint8_t *p, size_t n, std::string &out, unsigned depth = 0)
{
    std::vector<std::string> fields;
    bool bad = false;
    Child c;
    while (next_child(p, n, c, bad)) {
        if (c.id == ID_VOID || c.id == ID_CRC32 ||
            (depth == 0 && (c.id == ID_TRACKNUMBER || c.id == ID_TRACKUID))) {
            continue;
        }
        std::string body;
        switch (c.id) {
        case 0x41E4: case 0x6624: case 0xE0: case 0x55B0: case 0x55D0:
        case 0x7670: case 0xE1: case 0xE2: case 0xE3: case 0xE4: case 0xE9:
        case 0x6D80: case 0x6240: case 0x5034: case 0x5035: case 0x47E7:
            if (depth >= 8 || !track_format(c.data, c.size, body, depth + 1)) {
                return false;
            }
            break;
        case 0x537F: // TrackOffset is signed.
            if (c.size > 8) {
                return false;
            }
            while (c.size > 1 && c.data[0] == ((c.data[1] & 0x80) ? 0xff : 0)) {
                c.data++;
                c.size--;
            }
            body.assign(reinterpret_cast<const char *>(c.data), c.size);
            break;
        // Track flags, timing, block addition mappings and translations.
        case ID_TRACKTYPE: case ID_DEFAULTDURATION: case 0xB9: case 0x88:
        case 0x55AA: case 0x55AB: case 0x55AC: case 0x55AD: case 0x55AE:
        case 0x55AF: case 0x9C: case 0x6DE7: case 0x6DF8: case 0x234E7A:
        case 0x55EE: case 0x41F0: case 0x41E7: case 0x7446: case 0xAA:
        case 0x6FAB: case 0x56AA: case 0x56BB: case 0x66BF: case 0x66FC:
        // Video geometry, colour and projection.
        case 0x9A: case 0x9D: case 0x53B8: case 0x53C0: case 0x53B9:
        case 0xB0: case 0xBA: case 0x54AA: case 0x54BB: case 0x54CC:
        case 0x54DD: case 0x54B0: case 0x54BA: case 0x54B2: case 0x54B3:
        case 0x55B1: case 0x55B2: case 0x55B3: case 0x55B4: case 0x55B5:
        case 0x55B6: case 0x55B7: case 0x55B8: case 0x55B9: case 0x55BA:
        case 0x55BB: case 0x55BC: case 0x55BD: case 0x7671:
        // Audio, track operations and content encodings.
        case 0x9F:
        case 0x6264: case 0x52F1: case 0xE5: case 0xE6: case 0xED:
        case 0xC0: case 0xC6: case 0xC7: case 0x5031: case 0x5032:
        case 0x5033: case 0x4254: case 0x47E1: case 0x47E8: case 0x47E5:
        case 0x47E6:
            if (c.size > 8) {
                return false;
            }
            while (c.size && *c.data == 0) {
                c.data++;
                c.size--;
            }
            [[fallthrough]];
        default:
            body.assign(reinterpret_cast<const char *>(c.data), c.size);
        }
        fields.emplace_back();
        put_element(fields.back(), c.id, body);
    }
    std::sort(fields.begin(), fields.end());
    for (const std::string &field : fields) {
        out += field;
    }
    return !bad;
}

// Track number, relative time and flags of a Block or SimpleBlock body.
bool block_head(const uint8_t *p, size_t n, uint64_t &track, int &rel,
                uint8_t &flags, size_t &header)
{
    if (n == 0 || p[0] == 0) {
        return false;
    }
    size_t len = 1;
    uint8_t mask = 0x80;
    for (; !(p[0] & mask); mask >>= 1) {
        len++;
    }
    if (n < len + 3) {
        return false;
    }
    track = p[0] & (mask - 1);
    for (size_t i = 1; i < len; i++) {
        track = (track << 8) | p[i];
    }
    rel = int16_t((p[len] << 8) | p[len + 1]);
    flags = p[len + 2];
    header = len + 3;
    return true;
}

/*
  A thermal Cluster of the camera's profile: a Timestamp and one unlaced
  block of the thermal track at relative time 0. Gives the block element
  (BlockGroup or SimpleBlock) to copy.
 */
bool thermal_block(const uint8_t *data, size_t n, uint64_t track,
                   uint64_t &ts, const uint8_t *&block, size_t &block_size,
                   uint8_t out_track = 0, std::string *mapped = nullptr)
{
    uint32_t id = 0;
    uint64_t size = 0;
    size_t header = 0;
    bool unknown = false;
    if (ebml_head(data, n, id, size, header, unknown) != 1 || unknown
        || id != ID_CLUSTER || size != n - header) {
        return false;
    }
    const uint8_t *p = data + header;
    size_t left = n - header;
    bool bad = false, have_ts = false;
    block = nullptr;
    Child c;
    while (next_child(p, left, c, bad)) {
        if (c.id == ID_TIMESTAMP) {
            if (have_ts || !read_uint(c, ts)) {
                return false;
            }
            have_ts = true;
        } else if (c.id == ID_SIMPLEBLOCK || c.id == ID_BLOCKGROUP) {
            if (block != nullptr) {
                return false;
            }
            const uint8_t *b = c.data;
            size_t bn = c.size;
            if (c.id == ID_BLOCKGROUP) {
                const uint8_t *g = c.data;
                size_t gn = c.size;
                Child gc;
                b = nullptr;
                while (next_child(g, gn, gc, bad)) {
                    if (gc.id == ID_BLOCK) {
                        if (b != nullptr) {
                            return false;
                        }
                        b = gc.data;
                        bn = gc.size;
                    }
                }
                if (bad || b == nullptr) {
                    return false;
                }
            }
            uint64_t number = 0;
            int rel = 0;
            uint8_t flags = 0;
            size_t bh = 0;
            if (!block_head(b, bn, number, rel, flags, bh) || number != track
                || rel != 0 || (flags & 0x06)) {
                return false;
            }
            block = c.whole;
            block_size = c.whole_size;
            if (mapped && out_track != track) {
                mapped->assign(reinterpret_cast<const char *>(block), block_size);
                // Keep the track VINT's width. Both numbers fit in seven bits.
                const size_t width = bh - 3;
                (*mapped)[size_t(b - block) + width - 1] =
                    char((width == 1 ? 0x80 : 0) | out_track);
                if (c.id == ID_BLOCKGROUP) {
                    // The group's optional CRC no longer covers the same bytes.
                    const uint8_t *g = c.data;
                    size_t gn = c.size;
                    Child gc;
                    while (next_child(g, gn, gc, bad)) {
                        if (gc.id == ID_CRC32) {
                            (*mapped)[gc.whole - block] = char(ID_VOID);
                        }
                    }
                }
                block = reinterpret_cast<const uint8_t *>(mapped->data());
            }
        } else if (c.id != ID_CRC32 && c.id != ID_VOID) {
            return false;
        }
    }
    return !bad && have_ts && block != nullptr;
}

}  // namespace

bool video_mux_target(const std::string &path, int &a, int &b)
{
    // /mux/A,B with single-digit slot numbers
    if (path.size() != 8 || path.compare(0, 5, "/mux/") != 0
        || path[6] != ',') {
        return false;
    }
    if (path[5] < '1' || path[5] > '9' || path[7] < '1' || path[7] > '9') {
        return false;
    }
    a = path[5] - '0';
    b = path[7] - '0';
    return true;
}

void MuxWalker::reset(void)
{
    *this = MuxWalker();
}

bool MuxWalker::take_info(const uint8_t *p, size_t n)
{
    bool bad = false;
    Child c;
    while (next_child(p, n, c, bad)) {
        uint64_t scale = 0;
        if (c.id == ID_TIMESTAMPSCALE
            && (!read_uint(c, scale) || scale != 1000000)) {
            return false;
        }
    }
    return !bad;
}

bool MuxWalker::take_tracks(const uint8_t *p, size_t n)
{
    bool bad = false;
    Child c;
    std::string body;
    uint64_t number = 0;
    unsigned entries = 0;
    while (next_child(p, n, c, bad)) {
        if (c.id != ID_TRACKENTRY) {
            continue;
        }
        if (++entries > 1) {
            return false;
        }
        const uint8_t *e = c.data;
        size_t en = c.size;
        Child ec;
        bool codec = false;
        while (next_child(e, en, ec, bad)) {
            if (ec.id == ID_TRACKNUMBER) {
                if (!read_uint(ec, number)) {
                    return false;
                }
            } else if (ec.id == ID_CODECID) {
                codec = true;
                body.append(reinterpret_cast<const char *>(ec.whole),
                            ec.whole_size);
            } else if (ec.id != ID_TRACKUID && ec.id != ID_CRC32
                       && ec.id != ID_VOID && ec.id != ID_DEFAULTDURATION) {
                // DefaultDuration is ffmpeg's guess from a short probe,
                // and differs from one start to the next on one stream
                body.append(reinterpret_cast<const char *>(ec.whole),
                            ec.whole_size);
            }
        }
        if (bad || !codec || number == 0) {
            return false;
        }
    }
    if (bad || entries != 1 || (!track_.empty() && track_ != body)) {
        return false;
    }
    track_ = body;
    src_track_ = number;
    return true;
}

bool MuxWalker::take_block(const uint8_t *p, size_t n, bool key)
{
    uint64_t number = 0;
    int rel = 0;
    uint8_t flags = 0;
    size_t header = 0;
    if (!block_head(p, n, number, rel, flags, header)) {
        return false;
    }
    if (number != src_track_ || !have_cluster_ || (flags & 0x06)) {
        return true;    // not ours, or laced: not carried
    }
    MuxFrame f;
    f.ts_ms = int64_t(cluster_ts_) + rel;
    f.key = key;
    f.data = p + header;
    f.size = n - header;
    frames_.push_back(f);
    return true;
}

bool MuxWalker::take_group(const uint8_t *p, size_t n)
{
    bool bad = false, key = true;
    const uint8_t *block = nullptr;
    size_t block_size = 0;
    Child c;
    while (next_child(p, n, c, bad)) {
        if (c.id == ID_REFERENCE) {
            key = false;
        } else if (c.id == ID_BLOCK) {
            block = c.data;
            block_size = c.size;
        }
    }
    if (bad || block == nullptr) {
        return false;
    }
    return take_block(block, block_size, key);
}

bool MuxWalker::feed(const uint8_t *buf, size_t n)
{
    // frames of the last call pointed into pending_
    pending_.erase(pending_.begin(), pending_.begin() + ptrdiff_t(done_));
    done_ = 0;
    frames_.clear();
    if (skip_ > 0) {
        const size_t take = n < skip_ ? n : size_t(skip_);
        skip_ -= take;
        buf += take;
        n -= take;
    }
    pending_.insert(pending_.end(), buf, buf + n);
    while (done_ < pending_.size()) {
        const uint8_t *p = pending_.data() + done_;
        const size_t have = pending_.size() - done_;
        uint32_t id = 0;
        uint64_t size = 0;
        size_t header = 0;
        bool unknown = false;
        const int r = ebml_head(p, have, id, size, header, unknown);
        if (r < 0) {
            return false;
        }
        if (r == 0) {
            break;
        }
        if (id == ID_SEGMENT || id == ID_CLUSTER) {
            // walked, not buffered: their children follow
            if (id == ID_SEGMENT) {
                in_segment_ = true;
            } else if (!in_segment_ || track_.empty()) {
                return false;
            }
            have_cluster_ = false;
            done_ += header;
            continue;
        }
        if (unknown) {
            return false;
        }
        const bool wanted = id == ID_INFO || id == ID_TRACKS
            || id == ID_TIMESTAMP || id == ID_SIMPLEBLOCK
            || id == ID_BLOCKGROUP;
        if (!wanted) {
            // SeekHead, Void, Tags, CRC-32, the EBML header
            const uint64_t total = header + size;
            const size_t take = total < have ? size_t(total) : have;
            skip_ = total - take;
            done_ += take;
            continue;
        }
        const bool media = id == ID_SIMPLEBLOCK || id == ID_BLOCKGROUP;
        if (size > (media ? VIDEO_MUX_MAX_FRAME + 4096 : VIDEO_MUX_MAX_HEAD)) {
            return false;
        }
        if (have < header + size) {
            break;
        }
        const uint8_t *body = p + header;
        const size_t bn = size_t(size);
        bool ok = true;
        if (id == ID_INFO) {
            ok = take_info(body, bn);
        } else if (id == ID_TRACKS) {
            ok = take_tracks(body, bn);
        } else if (id == ID_TIMESTAMP) {
            Child c { id, body, bn, p, header + bn };
            // far below where adding a block's offset could overflow
            ok = read_uint(c, cluster_ts_) && cluster_ts_ < (uint64_t(1) << 62);
            have_cluster_ = ok;
        } else if (id == ID_SIMPLEBLOCK) {
            uint64_t number = 0;
            int rel = 0;
            uint8_t flags = 0;
            size_t bh = 0;
            ok = block_head(body, bn, number, rel, flags, bh)
                && take_block(body, bn, (flags & 0x80) != 0);
        } else {
            ok = take_group(body, bn);
        }
        if (!ok) {
            return false;
        }
        done_ += header + bn;
    }
    return true;
}

bool MuxThermalHead::parse(const std::string &prefix)
{
    const uint8_t *p = reinterpret_cast<const uint8_t *>(prefix.data());
    size_t n = prefix.size();
    track.clear();
    format.clear();
    track_uid.clear();
    track_number = 0;
    while (n > 0) {
        uint32_t id = 0;
        uint64_t size = 0;
        size_t header = 0;
        bool unknown = false;
        if (ebml_head(p, n, id, size, header, unknown) != 1) {
            return false;
        }
        if (id == ID_SEGMENT) {
            p += header;
            n -= header;
            continue;
        }
        if (unknown || size > n - header) {
            return false;
        }
        const uint8_t *body = p + header;
        size_t bn = size_t(size);
        p += header + bn;
        n -= header + bn;
        bool bad = false;
        Child c;
        if (id == ID_INFO) {
            while (next_child(body, bn, c, bad)) {
                uint64_t scale = 0;
                if (c.id == ID_TIMESTAMPSCALE
                    && (!read_uint(c, scale) || scale != 1000000)) {
                    return false;
                }
            }
        } else if (id == ID_TRACKS) {
            while (next_child(body, bn, c, bad)) {
                if (c.id == ID_CRC32 || c.id == ID_VOID) {
                    continue;
                }
                if (c.id != ID_TRACKENTRY || !track.empty()) {
                    return false;   // one track, and nothing else
                }
                const uint8_t *e = c.data;
                size_t en = c.size;
                Child ec;
                bool ffv1 = false, video = false;
                while (next_child(e, en, ec, bad)) {
                    uint64_t v = 0;
                    if (ec.id == ID_TRACKNUMBER) {
                        if (!read_uint(ec, track_number)) {
                            return false;
                        }
                    } else if (ec.id == ID_TRACKUID) {
                        track_uid.assign(
                            reinterpret_cast<const char *>(ec.data), ec.size);
                    } else if (ec.id == ID_TRACKTYPE) {
                        video = read_uint(ec, v) && v == 1;
                    } else if (ec.id == ID_CODECID) {
                        ffv1 = ec.size == 6 && memcmp(ec.data, "V_FFV1", 6) == 0;
                    }
                }
                // a one-byte track number, so a Block is copied as it is
                if (bad || !ffv1 || !video || track_number == 0
                    || track_number > 126 || !track_format(c.data, c.size, format)) {
                    return false;
                }
                track.assign(reinterpret_cast<const char *>(c.whole),
                             c.whole_size);
            }
        }
        if (bad) {
            return false;
        }
    }
    return !track.empty();
}

int64_t MuxClock::map(int64_t src_ms, int64_t now_ms)
{
    if (arrival_only_) {
        return now_ms;
    }
    const int64_t d = now_ms - src_ms;
    if (!have_) {
        have_ = true;
        offset_ = d;
        last_creep_ms_ = now_ms;
        return now_ms;
    }
    const bool late = d - offset_ > VIDEO_MUX_GAP_MS;
    if (!late) {
        late_since_ms_ = -1;
    } else if (late_since_ms_ < 0) {
        late_since_ms_ = now_ms;
    }
    // Frames that arrive late in a burst keep their own times. Only a
    // source that stays late has a clock that jumped back or runs slow.
    if ((late && now_ms - late_since_ms_ > VIDEO_MUX_LATE_MS)
        || offset_ - d > VIDEO_MUX_GAP_MS) {
        late_since_ms_ = -1;
        if (rebases_ == 0 || now_ms - first_rebase_ms_ > 30000) {
            rebases_ = 0;
            first_rebase_ms_ = now_ms;
        }
        if (++rebases_ >= 3) {
            arrival_only_ = true;
            return now_ms;
        }
        offset_ = d;
    } else if (d < offset_) {
        // The least-delayed frame seen is the best estimate. A backlog
        // delivered in a burst, as when the remuxer starts at a keyframe
        // already past, is so closed up to the present: keeping its
        // spacing would leave this track that far behind the other.
        offset_ = d;
    } else if (!late && now_ms - last_creep_ms_ >= 1000) {
        // and lets the estimate follow a slow drift the other way
        last_creep_ms_ = now_ms;
        offset_++;
    }
    return src_ms + offset_;
}

int64_t VideoMux::now_ms(void) const
{
    struct timespec ts {};
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return int64_t(ts.tv_sec) * 1000 + ts.tv_nsec / 1000000 - start_ms_;
}

void VideoMux::begin(int port2, int epfd, int a, int b, time_t now)
{
    end();
    port2_ = port2;
    epfd_ = epfd;
    a_ = a;
    b_ = b;
    active_ = true;
    start_ms_ = 0;
    start_ms_ = now_ms();
    last_viewer_ = now;
    printf("[%d] video mux of slots %d and %d started\n", port2_, a, b);
}

void VideoMux::end(void)
{
    if (!active_) {
        return;
    }
    stop_remux();
    printf("[%d] video mux ended: %llu RGB and %llu thermal frames, "
           "%llu dropped\n", port2_, (unsigned long long)rgb_frames_,
           (unsigned long long)thermal_frames_, (unsigned long long)dropped_);
    ring_.release();
    scanner_ = VideoScanner();
    active_ = changed_ = ready_ = false;
    a_ = b_ = -1;
    viewers_ = 0;
    last_ts_ = -1;
    have_anchor_ = false;
    thermal_ = MuxThermalHead();
    have_thermal_ = thermal_checked_ = thermal_ok_ = false;
    thermal_clock_.reset();
    rgb_track_.clear();
    rgb_backward_ = 0;
    feed_pos_ = 0;
    retry_after_ = 0;
    rgb_frames_ = thermal_frames_ = dropped_ = 0;
}

void VideoMux::write_prefix(void)
{
    if (ready_ || !have_thermal_ || rgb_track_.empty()) {
        return;
    }
    rgb_number_ = thermal_.track_number == 1 ? 2 : 1;

    std::string ebml;
    put_uint(ebml, 0x4286, 1);
    put_uint(ebml, 0x42F7, 1);
    put_uint(ebml, 0x42F2, 4);
    put_uint(ebml, 0x42F3, 8);
    put_element(ebml, 0x4282, "matroska");
    put_uint(ebml, 0x4287, 4);
    put_uint(ebml, 0x4285, 2);

    // the SegmentUID names this run of the mux to a reconnecting viewer
    uint8_t uid[16];
    if (RAND_bytes(uid, sizeof(uid)) != 1) {
        for (size_t i = 0; i < sizeof(uid); i++) {
            uid[i] = uint8_t(rand());
        }
    }
    std::string info;
    put_uint(info, ID_TIMESTAMPSCALE, 1000000);
    put_element(info, 0x73A4, std::string(reinterpret_cast<char *>(uid), 16));
    put_element(info, 0x4D80, "SupportProxy");
    put_element(info, 0x5741, "SupportProxy");

    std::string entry;
    put_uint(entry, ID_TRACKNUMBER, rgb_number_);
    // fixed: the same format gives the same Tracks in every run. Not the
    // thermal track's, though.
    put_element(entry, ID_TRACKUID,
                thermal_.track_uid == "RGBvideo" ? "RGBvide2" : "RGBvideo");
    entry += rgb_track_;
    std::string tracks;
    put_element(tracks, ID_TRACKENTRY, entry);
    tracks += thermal_.track;

    std::string prefix;
    put_element(prefix, ID_EBML, ebml);
    prefix += std::string("\x18\x53\x80\x67\x01\xff\xff\xff\xff\xff\xff\xff", 12);
    put_element(prefix, ID_INFO, info);
    put_element(prefix, ID_TRACKS, tracks);

    // held only while there is something to send
    ring_.init(video_ring_bytes());
    scanner_.mux_begin(prefix);
    ready_ = true;
    need_key_ = true;
    printf("[%d] video mux ready: RGB track %u, thermal track %u\n",
           port2_, unsigned(rgb_number_), unsigned(thermal_.track_number));
}

uint64_t VideoMux::next_ts(int64_t mapped)
{
    // strictly increasing: a Cluster's timestamp identifies it
    if (mapped <= last_ts_) {
        mapped = last_ts_ + 1;
    }
    last_ts_ = mapped;
    return uint64_t(mapped);
}

void VideoMux::emit(uint64_t ts, const std::string &head, const uint8_t *body,
                    size_t n, bool rgb, bool key)
{
    std::string stamp;
    put_uint(stamp, ID_TIMESTAMP, ts);
    std::string start;
    put_id(start, ID_CLUSTER);
    put_size(start, stamp.size() + head.size() + n);
    start += stamp;
    start += head;

    const uint64_t at = ring_.write_pos();
    ring_.write(reinterpret_cast<const uint8_t *>(start.data()), start.size());
    ring_.write(body, n);
    // Thermal is independently joinable while RGB waits for a keyframe.
    if (((rgb && key) || (!rgb && need_key_)) && ring_.resident(at)) {
        anchor_ = at;
        have_anchor_ = true;
        scanner_.mux_anchor(at);
    } else if (have_anchor_ && !ring_.resident(anchor_)) {
        // Wait for the next joinable Cluster.
        have_anchor_ = false;
        scanner_.mux_no_anchor();
    }
}

/*
  The thermal publisher's head, as soon as slot B has it whole. Checked
  once for each publisher; a mux started under a publisher that then
  pauses need not wait for its next frame to tell viewers of the track.
 */
void VideoMux::thermal_head(const std::string &prefix)
{
    if (!active_ || changed_) {
        return;
    }
    if (!thermal_checked_) {
        thermal_checked_ = true;
        thermal_clock_.reset();
        MuxThermalHead head;
        thermal_ok_ = head.parse(prefix);
        if (!thermal_ok_) {
            printf("[%d] video mux: slot %d is not one FFV1 track with "
                   "millisecond timestamps; not carried\n", port2_, b_);
            changed_ = true;
            return;
        }
        if (have_thermal_ && head.format != thermal_.format) {
            changed_ = true;
            return;
        }
        thermal_input_number_ = head.track_number;
        if (!have_thermal_) {
            // Keep the identifiers advertised in the combined stream.
            thermal_ = head;
            have_thermal_ = true;
        }
        write_prefix();
    }
}

void VideoMux::thermal_cluster(const std::string &prefix, const uint8_t *data,
                               size_t n)
{
    thermal_head(prefix);
    if (!active_ || changed_ || !thermal_ok_ || !ready_) {
        return;
    }
    uint64_t ts = 0;
    const uint8_t *block = nullptr;
    size_t block_size = 0;
    std::string mapped;
    if (!thermal_block(data, n, thermal_input_number_, ts, block, block_size,
                       uint8_t(thermal_.track_number), &mapped)
        || ts > uint64_t(INT64_MAX / 2) || ahead_of_clock()) {
        dropped_++;
        return;
    }
    const uint64_t out = next_ts(thermal_clock_.map(int64_t(ts), now_ms()));
    emit(out, std::string(), block, block_size, false, true);
    thermal_frames_++;
}

void VideoMux::rgb_frame(const MuxFrame &f)
{
    const int64_t now = now_ms();
    if (!ready_) {
        need_key_ = true;
        return;
    }
    if (f.ts_ms < last_rgb_src_) {
        // A new keyframe or a jump back to the start of the GOP can
        // start a new clock epoch. Count reordering within a GOP.
        if (!f.key && f.ts_ms > rgb_key_src_) {
            if (rgb_backward_ < 3 && ++rgb_backward_ == 3) {
                printf("[%d] video mux: slot %d has B-pictures; RGB paused\n",
                       port2_, a_);
            }
        } else {
            rgb_key_src_ = f.ts_ms;
        }
        rgb_clock_.reset();
        need_key_ = true;
    }
    if (f.key) {
        rgb_key_src_ = f.ts_ms;
    }
    last_rgb_src_ = f.ts_ms;
    if (rgb_backward_ >= 3 || f.size > VIDEO_MUX_MAX_FRAME || (need_key_ && !f.key)
        || ahead_of_clock()) {
        need_key_ = true;
        dropped_++;
        return;
    }
    need_key_ = false;

    std::string head;
    put_id(head, ID_SIMPLEBLOCK);
    put_size(head, 4 + f.size);
    head.push_back(char(0x80 | rgb_number_));
    head.push_back(0);
    head.push_back(0);
    head.push_back(char(f.key ? 0x80 : 0));
    emit(next_ts(rgb_clock_.map(f.ts_ms, now)), head, f.data, f.size, true,
         f.key);
    rgb_frames_++;
}

/*
  Timestamps move on by at least a millisecond a frame, so more than a
  thousand frames a second would run them ahead of the clock for good.
  Frames that far ahead are dropped instead.
 */
bool VideoMux::ahead_of_clock(void)
{
    return last_ts_ - now_ms() > VIDEO_MUX_GAP_MS;
}

void VideoMux::reap_retired(void)
{
    for (size_t i = 0; i < retired_.size();) {
        int status = 0;
        const pid_t r = waitpid(retired_[i], &status, WNOHANG);
        if (r == retired_[i] || (r < 0 && errno != EINTR)) {
            retired_.erase(retired_.begin() + ptrdiff_t(i));
        } else {
            i++;
        }
    }
}

bool VideoMux::start_remux(void)
{
    int in[2], out[2];
    if (pipe(in) != 0) {
        return false;
    }
    if (pipe(out) != 0) {
        ::close(in[0]);
        ::close(in[1]);
        return false;
    }
    const pid_t pid = fork();
    if (pid < 0) {
        ::close(in[0]);
        ::close(in[1]);
        ::close(out[0]);
        ::close(out[1]);
        return false;
    }
    if (pid == 0) {
        video_backend_child_init(in[0], out[1]);
        // no nobuffer: it drops the first group of pictures
        const char *argv[] = {
            "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
            "-protocol_whitelist", "file,pipe",
            "-probesize", "32k", "-analyzeduration", "0",
            "-f", "mpegts", "-i", "pipe:0",
            "-map", "0:v:0", "-c", "copy",
            "-f", "matroska", "-live", "1", "-cluster_time_limit", "0",
            "-flush_packets", "1", "pipe:1", nullptr,
        };
        execvp("ffmpeg", const_cast<char *const *>(argv));
        _exit(127);
    }
    ::close(in[0]);
    ::close(out[1]);
    pid_ = pid;
    in_fd_ = in[1];
    out_fd_ = out[0];
    struct epoll_event ev {};
    ev.events = EPOLLIN;
    ev.data.fd = out_fd_;
    // edge-triggered: one wake-up when a full pipe has room again
    struct epoll_event room {};
    room.events = EPOLLOUT | EPOLLET;
    room.data.fd = in_fd_;
    // a blocking pipe, or output nobody is told of, would stall the loop
    if (fcntl(in_fd_, F_SETFL, fcntl(in_fd_, F_GETFL, 0) | O_NONBLOCK) != 0
        || fcntl(out_fd_, F_SETFL, fcntl(out_fd_, F_GETFL, 0) | O_NONBLOCK) != 0
        || epoll_ctl(epfd_, EPOLL_CTL_ADD, out_fd_, &ev) != 0
        || epoll_ctl(epfd_, EPOLL_CTL_ADD, in_fd_, &room) != 0) {
        stop_remux();
        return false;
    }
    walker_.reset();
    rgb_clock_.reset();
    need_key_ = true;
    last_rgb_src_ = rgb_key_src_ = INT64_MIN;
    rgb_backward_ = 0;
    fed_since_output_ = 0;
    printf("[%d] video mux remuxer pid %d for slot %d\n", port2_, int(pid_), a_);
    return true;
}

void VideoMux::stop_remux(void)
{
    if (out_fd_ >= 0) {
        closed_.push_back(out_fd_);
        epoll_ctl(epfd_, EPOLL_CTL_DEL, out_fd_, nullptr);
        ::close(out_fd_);
        out_fd_ = -1;
    }
    if (in_fd_ >= 0) {
        closed_.push_back(in_fd_);
        epoll_ctl(epfd_, EPOLL_CTL_DEL, in_fd_, nullptr);
        ::close(in_fd_);
        in_fd_ = -1;
    }
    if (pid_ > 0) {
        // reaped from tick(): waiting here would hold up every slot
        kill(pid_, SIGKILL);
        retired_.push_back(pid_);
        pid_ = -1;
        reap_retired();
    }
    walker_.reset();
    need_key_ = true;
}

void VideoMux::rgb_ended(void)
{
    stop_remux();
    // the next stream has its own offsets, and may start at once
    feed_pos_ = 0;
    retry_after_ = 0;
}

void VideoMux::pump_rgb(const VideoRing &ring, const VideoScanner &scanner,
                        time_t now)
{
    if (!active_ || changed_) {
        return;
    }
    if (pid_ <= 0) {
        uint64_t anchor = 0;
        // an anchor past what the last remuxer was given: nothing is
        // muxed twice
        if (now < retry_after_
            || !scanner.join_offset(anchor) || anchor < feed_pos_
            || !ring.resident(anchor)) {
            return;
        }
        retry_after_ = now + VIDEO_MUX_RESTART_S;
        if (!start_remux()) {
            printf("[%d] video mux: remuxer failed to start\n", port2_);
            return;
        }
        feed_pos_ = anchor;
        last_output_ = now;
    }
    size_t budget = 256 * 1024;
    feed_blocked_ = false;
    if (feed_pos_ < ring.write_pos()) {
        if (now - last_input_ > 1) {
            // input after a pause: the wait for output starts again
            input_since_ = now;
        }
        last_input_ = now;
    }
    while (budget > 0 && feed_pos_ < ring.write_pos()) {
        if (!ring.resident(feed_pos_)) {
            printf("[%d] video mux: remuxer fell behind slot %d\n",
                   port2_, a_);
            stop_remux();
            feed_pos_ = ring.write_pos();
            return;
        }
        uint8_t chunk[16384];
        const size_t got = ring.read_at(feed_pos_, chunk,
                                        budget < sizeof(chunk) ? budget
                                                               : sizeof(chunk));
        if (got == 0) {
            break;
        }
        const ssize_t w = ::write(in_fd_, chunk, got);
        if (w < 0) {
            if (errno == EINTR) {
                continue;
            }
            if (errno != EAGAIN && errno != EWOULDBLOCK) {
                stop_remux();
            } else {
                // the pipe's EPOLLOUT wakes the loop when there is room
                feed_blocked_ = true;
            }
            return;
        }
        feed_pos_ += uint64_t(w);
        fed_since_output_ += uint64_t(w);
        budget -= size_t(w);
        if (size_t(w) < got) {
            feed_blocked_ = true;
            break;
        }
    }
}

void VideoMux::on_output(time_t now)
{
    size_t budget = 1024 * 1024;
    while (out_fd_ >= 0 && budget > 0) {
        uint8_t buf[65536];
        const ssize_t n = ::read(out_fd_, buf, sizeof(buf));
        if (n < 0) {
            if (errno == EINTR) {
                continue;
            }
            if (errno != EAGAIN && errno != EWOULDBLOCK) {
                stop_remux();
            }
            return;
        }
        if (n == 0) {
            printf("[%d] video mux: remuxer exited\n", port2_);
            stop_remux();
            return;
        }
        budget -= size_t(n) < budget ? size_t(n) : budget;
        if (!walker_.feed(buf, size_t(n))) {
            printf("[%d] video mux: remuxer output not understood\n", port2_);
            stop_remux();
            return;
        }
        if (!walker_.track().empty() && walker_.track() != rgb_track_) {
            if (!rgb_track_.empty()) {
                changed_ = true;
                return;
            }
            if (walker_.track().size() > VIDEO_MUX_MAX_HEAD) {
                stop_remux();
                return;
            }
            rgb_track_ = walker_.track();
            write_prefix();
        }
        for (const MuxFrame &f : walker_.frames()) {
            rgb_frame(f);
        }
        if (!walker_.frames().empty()) {
            last_output_ = now;
            fed_since_output_ = 0;
        }
    }
}

void VideoMux::tick(time_t now)
{
    reap_retired();
    if (!active_) {
        return;
    }
    // Input still arriving, a good deal of it taken or the pipe full, and
    // nothing to show for it. A publisher that pauses, or the tail of a
    // frame, is neither.
    if (pid_ > 0 && now - last_input_ <= 1
        && (feed_blocked_ || fed_since_output_ >= VIDEO_MUX_STALL_BYTES)
        && now - last_output_ > VIDEO_MUX_STALL_S
        && now - input_since_ > VIDEO_MUX_STALL_S) {
        printf("[%d] video mux: remuxer produced nothing for %d s\n",
               port2_, VIDEO_MUX_STALL_S);
        stop_remux();
    }
    printf("[%d] video mux stats: %u viewers, %llu RGB and %llu thermal "
           "frames, %llu dropped, %s%s\n", port2_, viewers_,
           (unsigned long long)rgb_frames_,
           (unsigned long long)thermal_frames_, (unsigned long long)dropped_,
           ready_ ? "ready" : "waiting",
           rgb_clock_.arrival_only() ? ", RGB on arrival times" : "");
}

// --- self-test and fuzz ---------------------------------------------------

namespace {

std::string el(uint32_t id, const std::string &body)
{
    std::string out;
    put_element(out, id, body);
    return out;
}

std::string un(uint32_t id, uint64_t v)
{
    std::string out;
    put_uint(out, id, v);
    return out;
}

// what the remuxer writes for a two-frame stream, extras included
std::string sample_remux(uint64_t scale = 1000000, unsigned entries = 1)
{
    const std::string entry = un(ID_TRACKNUMBER, 7) + un(ID_TRACKUID, 99)
        + un(ID_TRACKTYPE, 1) + el(ID_CODECID, "V_MPEGH/ISO/HEVC")
        + un(ID_DEFAULTDURATION, 16666666) + el(0x63A2, "private");
    std::string tracks = el(ID_CRC32, "crc!");
    for (unsigned i = 0; i < entries; i++) {
        tracks += el(ID_TRACKENTRY, entry);
    }
    std::string s = el(ID_EBML, "head");
    s += std::string("\x18\x53\x80\x67\x01\xff\xff\xff\xff\xff\xff\xff", 12);
    s += el(0x114D9B74, "seek") + el(ID_VOID, std::string(40, '\0'));
    s += el(ID_INFO, un(ID_TIMESTAMPSCALE, scale) + el(0x4D80, "lavf"));
    s += el(ID_TRACKS, tracks) + el(0x1254C367, "tags");
    s += el(ID_CLUSTER, un(ID_TIMESTAMP, 100) + el(ID_CRC32, "crc!")
            + el(ID_SIMPLEBLOCK, std::string("\x87\x00\x00\x80key", 7)));
    // an unknown-size Cluster with a BlockGroup
    s += std::string("\x1f\x43\xb6\x75\x01\xff\xff\xff\xff\xff\xff\xff", 12);
    s += un(ID_TIMESTAMP, 130);
    s += el(ID_BLOCKGROUP, el(ID_BLOCK, std::string("\x87\x00\x03\x00" "delta", 9))
            + un(0x9B, 33) + el(ID_REFERENCE, "\xdf"));
    return s;
}

std::string sample_thermal_head(const char *codec = "V_FFV1",
                                unsigned entries = 1)
{
    const std::string entry = un(ID_TRACKNUMBER, 1) + un(ID_TRACKUID, 5)
        + un(ID_TRACKTYPE, 1) + el(ID_CODECID, codec) + el(0x41E4, el(0x41A4, "mapping"));
    std::string tracks;
    for (unsigned i = 0; i < entries; i++) {
        tracks += el(ID_TRACKENTRY, entry);
    }
    return el(ID_EBML, "head")
        + std::string("\x18\x53\x80\x67\x01\xff\xff\xff\xff\xff\xff\xff", 12)
        + el(ID_INFO, un(ID_TIMESTAMPSCALE, 1000000)) + el(ID_TRACKS, tracks);
}

std::string sample_thermal_cluster(int track = 1, int rel = 0,
                                   unsigned blocks = 1)
{
    std::string block;
    block.push_back(char(0x80 | track));
    block.push_back(char(rel >> 8));
    block.push_back(char(rel));
    block.push_back(0);
    block += "pixels";
    const std::string group = el(ID_BLOCKGROUP, el(ID_BLOCK, block)
                                 + el(0x75A1, "additions"));
    std::string body = un(ID_TIMESTAMP, 4321);
    for (unsigned i = 0; i < blocks; i++) {
        body += group;
    }
    return el(ID_CLUSTER, body);
}

bool walk(const std::string &s, size_t step, std::vector<std::string> &frames,
          std::vector<int64_t> &times, std::vector<bool> &keys,
          std::string &track)
{
    MuxWalker w;
    w.reset();
    for (size_t at = 0; at < s.size(); at += step) {
        const size_t n = std::min(step, s.size() - at);
        if (!w.feed(reinterpret_cast<const uint8_t *>(s.data()) + at, n)) {
            return false;
        }
        for (const MuxFrame &f : w.frames()) {
            frames.emplace_back(reinterpret_cast<const char *>(f.data), f.size);
            times.push_back(f.ts_ms);
            keys.push_back(f.key);
        }
    }
    track = w.track();
    return true;
}

#define MUX_CHECK(cond) do { if (!(cond)) { \
    printf("videomux selftest failed at line %d: %s\n", __LINE__, #cond); \
    return 1; } } while (0)

}  // namespace

int videomux_selftest(void)
{
    int a = 0, b = 0;
    MUX_CHECK(video_mux_target("/mux/1,3", a, b) && a == 1 && b == 3);
    MUX_CHECK(!video_mux_target("/mux/1+3", a, b));
    MUX_CHECK(!video_mux_target("/mux/0,3", a, b));
    MUX_CHECK(!video_mux_target("/mux/1,3/", a, b));
    MUX_CHECK(!video_mux_target("/v1.ts", a, b));

    const std::string remux = sample_remux();
    for (size_t step : { size_t(1), size_t(7), remux.size() }) {
        std::vector<std::string> frames;
        std::vector<int64_t> times;
        std::vector<bool> keys;
        std::string track;
        MUX_CHECK(walk(remux, step, frames, times, keys, track));
        MUX_CHECK(frames.size() == 2);
        MUX_CHECK(frames[0] == "key" && times[0] == 100 && keys[0]);
        MUX_CHECK(frames[1] == "delta" && times[1] == 133 && !keys[1]);
        // the number and UID are ours to assign, and the probed frame
        // duration is not part of the format
        MUX_CHECK(track == un(ID_TRACKTYPE, 1)
                  + el(ID_CODECID, "V_MPEGH/ISO/HEVC") + el(0x63A2, "private"));
    }
    {
        std::vector<std::string> frames;
        std::vector<int64_t> times;
        std::vector<bool> keys;
        std::string track;
        MUX_CHECK(!walk(sample_remux(500000), 9, frames, times, keys, track));
        MUX_CHECK(!walk(sample_remux(1000000, 2), 9, frames, times, keys, track));
        // a Cluster before any Tracks
        const std::string early = el(ID_EBML, "head")
            + std::string("\x18\x53\x80\x67\x01\xff\xff\xff\xff\xff\xff\xff", 12)
            + el(ID_CLUSTER, un(ID_TIMESTAMP, 1));
        MUX_CHECK(!walk(early, 5, frames, times, keys, track));
    }

    MuxThermalHead head;
    MUX_CHECK(head.parse(sample_thermal_head()));
    MUX_CHECK(head.track_number == 1);
    MUX_CHECK(head.track.find("mapping") != std::string::npos);
    MUX_CHECK(!head.parse(sample_thermal_head("V_VP9")));
    {
        // CRC-32 and Void beside the entry are allowed, and a new TrackUID
        // is the same format
        const std::string plain = sample_thermal_head();
        MuxThermalHead good, other;
        MUX_CHECK(good.parse(plain));
        std::string padded = plain, renamed = plain;
        const size_t tracks = padded.find("\x16\x54\xae\x6b");
        MUX_CHECK(tracks != std::string::npos);
        const std::string extra = el(ID_VOID, "zz") + el(ID_CRC32, "crc!");
        padded.insert(tracks + 8, extra);
        padded[tracks + 7] = char(uint8_t(padded[tracks + 7]) + extra.size());
        MUX_CHECK(other.parse(padded) && other.format == good.format);
        const size_t uid = renamed.find(un(ID_TRACKUID, 5));
        MUX_CHECK(uid != std::string::npos);
        renamed[uid + 6] = 9;   // two bytes of ID, four of size
        MUX_CHECK(other.parse(renamed) && other.format == good.format
                  && other.track != good.track);
    }
    MUX_CHECK(!head.parse(sample_thermal_head("V_FFV1", 2)));
    MUX_CHECK(!head.parse(sample_thermal_head().substr(0, 40)));

    uint64_t ts = 0;
    const uint8_t *block = nullptr;
    size_t block_size = 0;
    std::string c = sample_thermal_cluster();
    const auto bytes = [](const std::string &s) {
        return reinterpret_cast<const uint8_t *>(s.data());
    };
    MUX_CHECK(thermal_block(bytes(c), c.size(), 1, ts, block, block_size));
    MUX_CHECK(ts == 4321);
    MUX_CHECK(std::string(reinterpret_cast<const char *>(block), block_size)
              .find("additions") != std::string::npos);
    MUX_CHECK(!thermal_block(bytes(c), c.size(), 2, ts, block, block_size));
    c = sample_thermal_cluster(1, 5);
    MUX_CHECK(!thermal_block(bytes(c), c.size(), 1, ts, block, block_size));
    c = sample_thermal_cluster(1, 0, 2);
    MUX_CHECK(!thermal_block(bytes(c), c.size(), 1, ts, block, block_size));
    c = sample_thermal_cluster();
    MUX_CHECK(!thermal_block(bytes(c), c.size() - 1, 1, ts, block, block_size));

    {
        const std::string prefix = sample_thermal_head();
        VideoScanner scanner;
        scanner.matroska = true;
        scanner.feed(bytes(prefix), prefix.size() - 1, 0);
        MUX_CHECK(!scanner.tracks_complete());
        scanner.feed(bytes(prefix) + prefix.size() - 1, 1, prefix.size() - 1);
        uint64_t join = 0;
        MUX_CHECK(scanner.tracks_complete() && !scanner.join_offset(join));
    }
    {
        // A reconnect can use the RGB track's number and a wider block VINT.
        const std::string frame("\x40\x02\0\0\0pixels", 11);
        const std::string renumbered("\x40\x01\0\0\0pixels", 11);
        const std::string extra = el(0x75A1, "additions");
        for (bool group : {false, true}) {
            const std::string input = group
                ? el(ID_BLOCKGROUP, el(ID_CRC32, "crc!") + el(ID_BLOCK, frame) + extra)
                : el(ID_SIMPLEBLOCK, frame);
            const std::string expected = group
                ? el(ID_BLOCKGROUP, el(ID_VOID, "crc!") + el(ID_BLOCK, renumbered) + extra)
                : el(ID_SIMPLEBLOCK, renumbered);
            c = el(ID_CLUSTER, un(ID_TIMESTAMP, 1) + input);
            std::string mapped;
            MUX_CHECK(thermal_block(bytes(c), c.size(), 2, ts, block, block_size,
                                    1, &mapped));
            MUX_CHECK(block == bytes(mapped) && block_size == expected.size()
                      && mapped == expected);
        }
    }

    {
        VideoMux mux;
        mux.begin(0, -1, 0, 1, 0);
        mux.thermal_head(sample_thermal_head());
        mux.rgb_track_ = un(ID_TRACKTYPE, 1);
        mux.write_prefix();
        const uint8_t pixel = 1;
        const auto frame = [&](int64_t ts_ms, bool key) {
            mux.rgb_frame({ts_ms, key, &pixel, 1});
        };
        frame(0, true);
        uint64_t key_at = 0, join = 0;
        MUX_CHECK(mux.scanner().join_offset(key_at));
        mux.start_ms_ -= 3000;
        c = sample_thermal_cluster();
        mux.thermal_cluster(sample_thermal_head(), bytes(c), c.size());
        frame(3000, false);
        MUX_CHECK(mux.rgb_frames_ == 2 && mux.scanner().join_offset(join)
                  && join == key_at);

        // Keyframes that reset the clock do not count as B-pictures.
        for (int i = 0; i < 4; i++) {
            frame(0, true);
            frame(100, false);
        }
        MUX_CHECK(mux.rgb_frames_ == 10 && mux.rgb_backward_ == 0);

        // One reordered frame per long GOP still identifies B-pictures.
        for (int gop = 1; gop <= 3; gop++) {
            const int start = gop * 100;
            frame(start, true);
            for (int i = 1; i <= 40; i++) {
                frame(start + i, false);
            }
            frame(start + 39, false);
        }
        MUX_CHECK(mux.rgb_backward_ == 3);
        const uint64_t carried = mux.rgb_frames_;
        frame(400, true);
        MUX_CHECK(mux.rgb_frames_ == carried);

        mux.ring_.init(4096);
        const std::string large(4096, 'x');
        for (bool rgb : {true, false}) {
            mux.emit(500, "", &pixel, 1, rgb, true);
            MUX_CHECK(mux.scanner().join_offset(join));
            mux.emit(501, "", bytes(large), large.size(), rgb, true);
            MUX_CHECK(!mux.scanner().join_offset(join));
        }
    }

    // a steady source keeps its own spacing
    MuxClock clock;
    clock.reset();
    MUX_CHECK(clock.map(5000, 100) == 100);
    MUX_CHECK(clock.map(5033, 140) == 133);
    MUX_CHECK(clock.map(5066, 166) == 166);
    // one jump is followed
    MUX_CHECK(clock.map(90000, 200) == 200);
    MUX_CHECK(clock.map(90040, 250) == 240);
    // a burst that arrives late keeps the spacing it was sent with
    MUX_CHECK(clock.map(90080, 3300) == 280);
    MUX_CHECK(clock.map(90120, 3310) == 320);
    // (one millisecond of creep towards a drifting source)
    MUX_CHECK(clock.map(93300, 3500) == 3501);
    MUX_CHECK(!clock.arrival_only());
    // a clock that does not run at our rate is not used
    clock.reset();
    int64_t now = 0;
    for (int i = 0; i < 700; i++, now += 33) {
        clock.map(i, now);
    }
    MUX_CHECK(clock.arrival_only());
    MUX_CHECK(clock.map(1, now) == now);
    printf("videomux selftest passed\n");
    return 0;
}

int videomux_fuzz(unsigned iterations, uint32_t seed)
{
    uint32_t state = seed ? seed : 1;
    const auto next = [&state](uint32_t below) {
        state = state * 1664525u + 1013904223u;
        return below ? (state >> 8) % below : 0;
    };
    const std::string inputs[] = {
        sample_remux(), sample_thermal_head(), sample_thermal_cluster(),
    };
    for (unsigned it = 0; it < iterations; it++) {
        std::string s = inputs[it % 3];
        const unsigned mutations = next(12);
        for (unsigned m = 0; m < mutations; m++) {
            const size_t at = next(uint32_t(s.size()));
            switch (next(4)) {
            case 0: s[at] = char(s[at] ^ (1 << next(8))); break;
            case 1: s[at] = char(next(256)); break;
            case 2: s[at] = char(0xff); break;
            default: s.resize(at + 1); break;
            }
        }
        const uint8_t *p = reinterpret_cast<const uint8_t *>(s.data());
        MuxWalker w;
        w.reset();
        for (size_t at = 0; at < s.size();) {
            const size_t n = std::min(size_t(1 + next(40)), s.size() - at);
            // a copy of exactly n bytes, so a read past it is out of bounds
            std::vector<uint8_t> part(p + at, p + at + n);
            if (!w.feed(part.data(), n)) {
                break;
            }
            for (const MuxFrame &f : w.frames()) {
                volatile uint8_t sink = 0;
                for (size_t i = 0; i < f.size; i++) {
                    sink = sink ^ f.data[i];
                }
            }
            at += n;
        }
        MuxThermalHead head;
        (void)head.parse(s);
        uint64_t ts = 0;
        const uint8_t *block = nullptr;
        size_t block_size = 0;
        std::vector<uint8_t> exact(p, p + s.size());
        if (thermal_block(exact.data(), exact.size(), 1, ts, block, block_size)
            && (block < exact.data()
                || block + block_size > exact.data() + exact.size())) {
            printf("videomux fuzz: block outside its Cluster (seed %u, "
                   "iteration %u)\n", seed, it);
            return 1;
        }
    }
    printf("videomux fuzz passed (%u iterations)\n", iterations);
    return 0;
}
