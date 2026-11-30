/*
  Browser HEVC decoder for the web viewer's software fallback.

  Input is Annex-B elementary stream with in-band VPS/SPS/PPS, fed in
  arbitrary chunks; the HEVC parser splits access units. One worker owns
  one decoder; terminating the worker frees everything.
 */
#include <emscripten.h>
#include <string.h>
#include <libavutil/log.h>
#include <libavutil/mem.h>
#include <libavcodec/avcodec.h>
#include <libswscale/swscale.h>

#define MAX_INPUT (4 * 1024 * 1024)
// bytes the parser may hold without finding the end of an access unit
#define MAX_AU (8 * 1024 * 1024)

static AVCodecContext *decoder;
static AVCodecParserContext *parser;
static AVPacket *packet;
static AVFrame *picture;
static struct SwsContext *convert;
static uint8_t *rgba;
static unsigned rgba_capacity;
// colourspace the conversion context was last set up for
// (a recreated context can reuse the old address, so the size and format
// are part of the key too)
static struct SwsContext *convert_set;
static int convert_matrix, convert_range, convert_w, convert_h, convert_dw, convert_fmt;

// pending input chunk, zero-padded for the parser
static uint8_t *input_buf;
static int input_len, input_pos;
static int64_t input_pts = AV_NOPTS_VALUE;
// an access unit the decoder has not accepted yet
static int packet_pending;
static int flushing;
static int since_au;

EMSCRIPTEN_KEEPALIVE int open_decoder(void)
{
    if (decoder) return -1;
    // the parser and decoder complain about every picture after a skip
    av_log_set_level(AV_LOG_FATAL);
    const AVCodec *hevc = avcodec_find_decoder(AV_CODEC_ID_HEVC);
    decoder = avcodec_alloc_context3(hevc);
    packet = av_packet_alloc();
    picture = av_frame_alloc();
    parser = av_parser_init(AV_CODEC_ID_HEVC);
    input_buf = av_malloc(MAX_INPUT + AV_INPUT_BUFFER_PADDING_SIZE);
    if (!decoder || !packet || !picture || !parser || !input_buf) return -1;
    decoder->thread_count = 1;
    decoder->max_pixels = 4096 * 2304;
    return avcodec_open2(decoder, hevc, NULL);
}

// Buffer for the next chunk. pts is 90 kHz, unwrapped, or negative if none.
EMSCRIPTEN_KEEPALIVE uint8_t *input(int length, double pts)
{
    if (length <= 0 || length > MAX_INPUT || input_pos < input_len) return NULL;
    memset(input_buf + length, 0, AV_INPUT_BUFFER_PADDING_SIZE);
    input_len = length;
    input_pos = 0;
    input_pts = pts < 0 ? AV_NOPTS_VALUE : (int64_t)pts;
    return input_buf;
}

/*
  Advance parsing and decoding. Returns 1 with a frame ready, 0 once the
  input chunk is used up and no frame is waiting, <0 on a decode error.
 */
EMSCRIPTEN_KEEPALIVE int step(void)
{
    for (;;) {
        int r = avcodec_receive_frame(decoder, picture);
        if (r == 0) return 1;
        if (r == AVERROR_INVALIDDATA) continue;
        if (r != AVERROR(EAGAIN) && r != AVERROR_EOF) return r;
        if (r == AVERROR_EOF) return 0;

        if (packet_pending) {
            r = avcodec_send_packet(decoder, packet);
            if (r == AVERROR(EAGAIN)) continue;   // drain frames first
            packet_pending = 0;
            av_packet_unref(packet);
            if (r < 0 && r != AVERROR_INVALIDDATA) return r;
            continue;
        }
        if (input_pos >= input_len && !flushing) return 0;

        uint8_t *out = NULL;
        int out_len = 0;
        const int remain = input_len - input_pos;
        const int used = av_parser_parse2(parser, decoder, &out, &out_len,
                                          remain > 0 ? input_buf + input_pos : NULL,
                                          remain, input_pts, AV_NOPTS_VALUE, 0);
        if (used < 0) return used;
        input_pos += used;
        since_au += used;
        // the timestamp belongs to the first access unit starting in this chunk
        if (used > 0) input_pts = AV_NOPTS_VALUE;
        if (out_len > 0) {
            since_au = 0;
            if (av_new_packet(packet, out_len) < 0) return AVERROR(ENOMEM);
            memcpy(packet->data, out, out_len);
            packet->pts = parser->pts;
            packet->dts = parser->dts;
            if (parser->key_frame == 1) packet->flags |= AV_PKT_FLAG_KEY;
            packet_pending = 1;
        } else if (flushing && remain == 0) {
            // parser drained: drain the decoder
            flushing = 0;
            avcodec_send_packet(decoder, NULL);
        } else if (used == 0 && remain > 0) {
            return AVERROR_INVALIDDATA;   // no progress
        }
        if (since_au > MAX_AU) return AVERROR(ENOMEM);
    }
}

// End of input: emit what the parser and decoder still hold.
EMSCRIPTEN_KEEPALIVE void flush(void)
{
    flushing = 1;
}

/*
  Drop partial and queued pictures after lost or skipped data. The decoder
  keeps the parameter sets it has seen, so it can resume at a keyframe
  whose VPS/SPS/PPS were in the dropped bytes. The parser is recreated:
  it finds access units from NAL headers alone.
 */
EMSCRIPTEN_KEEPALIVE int reset(void)
{
    av_parser_close(parser);
    parser = av_parser_init(AV_CODEC_ID_HEVC);
    if (!parser) return -1;
    avcodec_flush_buffers(decoder);
    av_packet_unref(packet);
    packet_pending = 0;
    flushing = 0;
    since_au = 0;
    input_len = input_pos = 0;
    input_pts = AV_NOPTS_VALUE;
    return 0;
}

// Display width: non-square pixels are scaled out so the picture has the
// right shape in a square-pixel canvas.
EMSCRIPTEN_KEEPALIVE int width(void)
{
    const AVRational sar = picture->sample_aspect_ratio;
    if (sar.num <= 0 || sar.den <= 0 || sar.num == sar.den) return picture->width;
    const int64_t w = ((int64_t)picture->width * sar.num + sar.den / 2) / sar.den;
    return w < 16 ? 16 : w > 8192 ? 8192 : (int)w;
}

EMSCRIPTEN_KEEPALIVE int height(void) { return picture->height; }

// presentation time in 90 kHz units, or -1
EMSCRIPTEN_KEEPALIVE double frame_pts(void)
{
    const int64_t pts = picture->best_effort_timestamp;
    return pts == AV_NOPTS_VALUE ? -1 : (double)pts;
}

EMSCRIPTEN_KEEPALIVE uint8_t *pixels(void)
{
    const int w = picture->width, h = picture->height, dw = width();
    if (w <= 0 || h <= 0 || (int64_t)w * h > decoder->max_pixels) return NULL;
    if ((int64_t)dw * h > decoder->max_pixels) return NULL;
    convert = sws_getCachedContext(convert, w, h, picture->format, dw, h, AV_PIX_FMT_RGBA,
                                   SWS_POINT, NULL, NULL, NULL);
    av_fast_malloc(&rgba, &rgba_capacity, (size_t)dw * h * 4);
    if (!convert || !rgba) return NULL;
    const int matrix = picture->colorspace == AVCOL_SPC_UNSPECIFIED
        ? (h >= 720 ? SWS_CS_ITU709 : SWS_CS_ITU601) : picture->colorspace;
    const int range = picture->color_range == AVCOL_RANGE_JPEG;
    // rebuilding the tables every frame is wasted work on a CPU-bound path
    if (convert != convert_set || matrix != convert_matrix || range != convert_range ||
        w != convert_w || h != convert_h || dw != convert_dw || picture->format != convert_fmt) {
        const int *coeff = sws_getCoefficients(matrix);
        sws_setColorspaceDetails(convert, coeff, range, coeff, 1, 0, 1<<16, 1<<16);
        convert_set = convert;
        convert_matrix = matrix;
        convert_range = range;
        convert_w = w;
        convert_h = h;
        convert_dw = dw;
        convert_fmt = picture->format;
    }
    uint8_t *planes[4] = { rgba };
    int strides[4] = { dw * 4 };
    return sws_scale(convert, (const uint8_t *const *)picture->data, picture->linesize,
                     0, h, planes, strides) == h ? rgba : NULL;
}
