/*
  The per-entry video child.

  Unlike the per-port-pair MAVLink child, this is a long-lived direct
  child of the parent, forked from reload_ports() and respawned by
  check_children(). Its lifetime is deliberately independent of any
  MAVLink session: the MAVLink child idles out after 10 s, and video has
  to survive that, and has to work with no MAVLink session at all when
  the entry has a publish password.

  Because the *child* binds the video ports, a video port simply does not
  exist unless the entry has video enabled -- the enable is structural
  rather than a policy check somewhere in a packet path.
 */
#pragma once

#include <stdint.h>
#include <sys/types.h>

#include "keydb.h"

// Number of listening fds a video child opens per configured slot
// (one UDP, one TCP).
#define VIDEO_FDS_PER_SLOT 2

/*
  Entry point for the video child. Called after the caller has done fd
  sanitation in the forked child. Never returns: it _exit()s.

  ready_fd is the write end of a pipe the parent reads once to learn
  whether every configured port bound. A single byte is written: 0 for
  success, or errno for the first failure. The fd is closed either way,
  so the parent's read never blocks if the child dies first.
 */
void video_child_main(int port2, int ready_fd, struct VideoHlsMark *mark,
                      struct EntryLive *live)
    __attribute__((noreturn));

/*
  Live per-entry state in an anonymous shared mapping the parent makes
  when it adds the entry, so the parent and every session and video child
  of the entry see one copy without touching a database. Accessed with
  __atomic builtins.
 */
#define ENTRY_ARMED_UNKNOWN 0
#define ENTRY_DISARMED      1
#define ENTRY_ARMED         2
struct EntryLive {
    uint32_t video_on;    // parent: KEY_FLAG_VIDEO, current as of its last reload
    uint32_t fc_sysid;    // parent: the entry's FC sysid filter, 0 = any
    /*
      ENTRY_ARMED_* in the low 2 bits, and above them a generation the
      parent bumps when the armed state it set no longer applies (another
      FC selected, the port reused). The session writes with a
      compare-and-swap on the generation it last saw, so it can never
      restore a state the parent has just cleared.
     */
    uint32_t armed;
    uint32_t arm_count;   // session: bumped on every arm
};
static inline uint32_t entry_armed_state(uint32_t w) { return w & 3u; }
static inline uint32_t entry_armed_gen(uint32_t w) { return w >> 2; }
static inline uint32_t entry_armed_word(uint32_t gen, uint32_t state)
{
    return (gen << 2) | state;
}
struct EntryLive *entry_live_alloc(void);

/*
  HLS counters a re-forked child must not fall back below. Each child
  starts its counters at its launch time, but a publisher sending faster
  than real time, or one that keeps resetting its timestamps, can push
  them past the wall clock, and a successor would then start lower and
  confuse a player that is still polling the same playlist URL.

  Lives in an anonymous shared mapping the parent creates once per entry
  and every child of that entry inherits, so it survives the child. The
  child refreshes it after every ingested packet and when a stream ends,
  so a kill loses nothing a player could have seen.
 */
struct VideoHlsMark *video_hls_mark_alloc(void);

// True if this entry should have a video child: video enabled and at
// least one port configured.
bool video_entry_wants_child(uint32_t flags, const uint32_t *video_ports);
