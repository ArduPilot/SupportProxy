/*
  Combined Matroska stream: one entry's MPEG-TS slot and its raw thermal
  (FFV1 Matroska) slot as two video tracks of one live stream.

  The TS slot is remuxed by a sandboxed ffmpeg child, so no codec
  bitstream is parsed here; this file only walks EBML. Thermal Clusters
  keep their BlockGroup bytes unless a reconnect needs track renumbering.

  A mux exists only while it has viewers. Its output goes to its own
  ring, and viewers are ordinary VideoViewers pointed at that ring.
 */
#pragma once

#include <stddef.h>
#include <stdint.h>
#include <sys/types.h>
#include <time.h>

#include <string>
#include <vector>

#include "videostream.h"
#include "videomkv.h"

// Kept this long after the last viewer leaves, so a reconnect finds the
// same stream.
#define VIDEO_MUX_LINGER_S 30
#define VIDEO_MUX_MAX_VIEWERS 8
// An HTTP viewer waits this long for the stream to start before a 503:
// the first viewer is what starts it.
#define VIDEO_MUX_HTTP_WAIT_S 5
// The remuxer is restarted no more often than this.
#define VIDEO_MUX_RESTART_S 5
// Input flowing with no output for this long: the remuxer is stuck.
#define VIDEO_MUX_STALL_S 5
#define VIDEO_MUX_STALL_BYTES (256u * 1024)
// Tolerance for skew between source timestamps and the mux clock.
#define VIDEO_MUX_GAP_MS 2000
// A source this long behind its own timestamps has a clock that is wrong,
// rather than frames that were held up.
#define VIDEO_MUX_LATE_MS 3000
// Largest frame carried, and the bound on anything buffered whole.
#define VIDEO_MUX_MAX_FRAME (4u * 1024 * 1024 - 64)
// Elements skipped whole (SeekHead, Tags, Info, Tracks) are far smaller.
#define VIDEO_MUX_MAX_HEAD 65536u

// How a viewer reaches the mux of its entry. Implemented by the video
// child, which owns the slots.
class VideoMuxGate {
public:
    // A viewer on slot `slot` asks for /mux/a,b (1-based). 0 if it may
    // have it, else the HTTP status to refuse with.
    virtual int mux_open(int slot, int a, int b) = 0;
    virtual const VideoRing &mux_ring(void) const = 0;
    virtual const VideoScanner &mux_scanner(void) const = 0;
protected:
    ~VideoMuxGate(void) {}
};

// /mux/A,B -> slot numbers as written (1-based)
bool video_mux_target(const std::string &path, int &a, int &b);

// One frame out of the remuxer.
struct MuxFrame {
    int64_t ts_ms;
    bool key;
    const uint8_t *data;
    size_t size;
};

/*
  Walks the remuxer's Matroska as it arrives. Tolerates what ffmpeg adds
  to a live pipe (SeekHead, Void, Tags, CRC-32, known or unknown Cluster
  sizes, SimpleBlocks or BlockGroups) and nothing else.
 */
class MuxWalker {
public:
    void reset(void);
    // False on malformed input: the caller restarts the remuxer.
    bool feed(const uint8_t *buf, size_t n);
    // The TrackEntry's children less its number and UID; empty until seen.
    const std::string &track(void) const { return track_; }
    // Frames completed by the last feed(); valid until the next call.
    const std::vector<MuxFrame> &frames(void) const { return frames_; }

private:
    std::vector<uint8_t> pending_;
    size_t done_ = 0;       // parsed bytes at the front of pending_
    uint64_t skip_ = 0;     // bytes of a skipped element still to come
    std::vector<MuxFrame> frames_;
    std::string track_;
    uint64_t src_track_ = 0;
    uint64_t cluster_ts_ = 0;
    bool in_segment_ = false;
    bool have_cluster_ = false;

    bool take_tracks(const uint8_t *p, size_t n);
    bool take_info(const uint8_t *p, size_t n);
    bool take_block(const uint8_t *p, size_t n, bool key);
    bool take_group(const uint8_t *p, size_t n);
};

/*
  The thermal publisher's head, checked against the camera's profile:
  one V_FFV1 video track, millisecond timestamps.
 */
struct MuxThermalHead {
    std::string track;          // TrackEntry, unchanged
    std::string format;         // TrackEntry fields excluding identifiers and padding
    std::string track_uid;
    uint64_t track_number = 0;
    bool parse(const std::string &prefix);
};

// Maps a source's timestamps onto the mux clock.
class MuxClock {
public:
    void reset(void) {
        have_ = false;
        arrival_only_ = false;
        rebases_ = 0;
        late_since_ms_ = -1;
    }
    int64_t map(int64_t src_ms, int64_t now_ms);
    bool arrival_only(void) const { return arrival_only_; }
private:
    bool have_ = false;
    bool arrival_only_ = false;
    int64_t offset_ = 0;
    int64_t last_creep_ms_ = 0;
    int64_t first_rebase_ms_ = 0;
    int64_t late_since_ms_ = -1;
    unsigned rebases_ = 0;
};

class VideoMux {
public:
    ~VideoMux(void) { end(); }

    bool active(void) const { return active_; }
    int slot_a(void) const { return a_; }
    int slot_b(void) const { return b_; }
    const VideoRing &ring(void) const { return ring_; }
    const VideoScanner &scanner(void) const { return scanner_; }

    void begin(int port2, int epfd, int a, int b, time_t now);
    // Forget everything. The caller has dropped the viewers.
    void end(void);

    // Set when a track came back with a different configuration; the
    // caller ends the mux.
    bool changed(void) const { return changed_; }

    void note_viewers(unsigned n, time_t now) {
        viewers_ = n;
        if (n) last_viewer_ = now;
    }
    bool idle(time_t now) const {
        return viewers_ == 0 && now - last_viewer_ > VIDEO_MUX_LINGER_S;
    }

    // Slot B: its publisher's complete head.
    void thermal_head(const std::string &prefix);
    // Slot B: one complete Cluster from the publisher whose head is `prefix`.
    void thermal_cluster(const std::string &prefix, const uint8_t *data,
                         size_t n);
    // Slot B has a new publisher, or none: its head is checked again.
    void thermal_ended(void) { thermal_checked_ = thermal_ok_ = false; }

    // Slot A: feed the remuxer from the slot's ring; start it if needed.
    void pump_rgb(const VideoRing &ring, const VideoScanner &scanner,
                  time_t now);
    // Slot A's stream ended: the next one starts a new remuxer at once.
    void rgb_ended(void);
    /*
      An event already fetched for a pipe closed since is stale, and its
      descriptor number may by now be a new connection's.
     */
    void events_fetched(void) { closed_.clear(); }
    bool stale_event(int fd) const {
        for (int c : closed_) {
            if (c == fd) return true;
        }
        return false;
    }
    // The remuxer's stdout and stdin, or -1.
    int out_fd(void) const { return out_fd_; }
    int in_fd(void) const { return in_fd_; }
    // Readable, or hung up.
    void on_output(time_t now);
    void tick(time_t now);

private:
    friend int videomux_selftest(void);
    bool active_ = false;
    bool changed_ = false;
    int port2_ = 0;
    int epfd_ = -1;
    int a_ = -1, b_ = -1;
    unsigned viewers_ = 0;
    time_t last_viewer_ = 0;

    VideoRing ring_;
    VideoScanner scanner_;
    bool ready_ = false;
    int64_t start_ms_ = 0;
    int64_t last_ts_ = -1;
    uint64_t anchor_ = 0;           // the join point given to the scanner
    bool have_anchor_ = false;

    // thermal
    MuxThermalHead thermal_;
    uint64_t thermal_input_number_ = 0;
    bool have_thermal_ = false;
    bool thermal_checked_ = false;  // the current publisher's head was read
    bool thermal_ok_ = false;       // and passed
    MuxClock thermal_clock_;

    // RGB
    pid_t pid_ = -1;
    int in_fd_ = -1;
    int out_fd_ = -1;
    uint64_t feed_pos_ = 0;
    time_t retry_after_ = 0;
    time_t last_output_ = 0;
    time_t last_input_ = 0;         // slot A last had bytes for the remuxer
    time_t input_since_ = 0;        // and has had them steadily since
    bool feed_blocked_ = false;     // and its pipe would take no more
    uint64_t fed_since_output_ = 0;
    MuxWalker walker_;
    std::string rgb_track_;
    MuxClock rgb_clock_;
    bool need_key_ = true;
    unsigned rgb_backward_ = 0;     // within-GOP reversals from this remuxer
    std::vector<pid_t> retired_;    // killed remuxers not yet reaped
    std::vector<int> closed_;       // pipes closed since events were fetched
    uint8_t rgb_number_ = 1;
    int64_t rgb_key_src_ = INT64_MIN;
    int64_t last_rgb_src_ = 0;

    uint64_t rgb_frames_ = 0, thermal_frames_ = 0, dropped_ = 0;

    int64_t now_ms(void) const;
    bool start_remux(void);
    void stop_remux(void);
    void reap_retired(void);
    bool ahead_of_clock(void);
    void write_prefix(void);
    void rgb_frame(const MuxFrame &f);
    uint64_t next_ts(int64_t mapped);
    void emit(uint64_t ts, const std::string &head, const uint8_t *body,
              size_t n, bool rgb, bool key);
};

int videomux_selftest(void);
int videomux_fuzz(unsigned iterations, uint32_t seed);
