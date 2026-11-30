#!/bin/sh
# Rebuild the checked-in browser HEVC decoder (Emscripten 3.1.69).
# Output: webadmin/static/vendor/hevc/hevc-codec.{js,wasm.gz}
set -eu
EMCC_VERSION=3.1.69
FFMPEG=ffmpeg-8.1.3
SHA256=7138d28c96d9d3e3af4ee3d8cad72741f8ffb40da90c1112235dea3ecd3178a3
repo=$(CDPATH='' cd -- "$(dirname -- "$0")/../.." && pwd)
build="$repo/build/hevc-wasm"
out="$repo/webadmin/static/vendor/hevc"
# a different Emscripten gives a different glue/WASM pair
case "$(emcc --version | head -1)" in
    *" $EMCC_VERSION "*) ;;
    *) echo "need Emscripten $EMCC_VERSION, have: $(emcc --version | head -1)" >&2; exit 1 ;;
esac
# keep build paths out of __FILE__ strings, so the output is the same anywhere
map_build="-ffile-prefix-map=$build/="
map_repo="-ffile-prefix-map=$repo/="
mkdir -p "$build" "$out"
cd "$build"
if [ ! -f "$FFMPEG/configure" ]; then
    if [ ! -f "$FFMPEG.tar.xz" ]; then
        # verified before it takes the final name, so a cut download is retried
        curl -fsSL -o "$FFMPEG.tar.xz.part" "https://ffmpeg.org/releases/$FFMPEG.tar.xz"
        echo "$SHA256  $FFMPEG.tar.xz.part" | sha256sum -c -
        mv "$FFMPEG.tar.xz.part" "$FFMPEG.tar.xz"
    fi
    echo "$SHA256  $FFMPEG.tar.xz" | sha256sum -c -
    tar xf "$FFMPEG.tar.xz"
fi
# make does not rebuild objects when flags change, so reconfigure from clean
if [ ! -f obj/ffbuild/config.mak ] || [ "$repo/webadmin/hevc/build.sh" -nt obj/ffbuild/config.mak ]; then
    rm -rf obj
fi
mkdir -p obj
cd obj
if [ ! -f ffbuild/config.mak ]; then
    "../$FFMPEG/configure" --cc=emcc --cxx=em++ --ar=emar --ranlib=emranlib \
      --nm="${NM:-emnm}" --enable-cross-compile --arch=wasm32 --target-os=none \
      --disable-everything --disable-autodetect --disable-programs --disable-doc \
      --disable-debug --disable-avformat --disable-avdevice --disable-avfilter \
      --disable-swresample --disable-network --disable-pthreads --disable-asm \
      --enable-decoder=hevc --enable-parser=hevc --enable-small \
      --extra-cflags="-O3 -msimd128 $map_build $map_repo"
fi
make -j"${JOBS:-16}" libavcodec/libavcodec.a libavutil/libavutil.a libswscale/libswscale.a
emcc -O3 -msimd128 "$map_build" "$map_repo" -I. -I"../$FFMPEG" "$repo/webadmin/hevc/decoder.c" \
    libavcodec/libavcodec.a libswscale/libswscale.a libavutil/libavutil.a \
    -sMODULARIZE -sEXPORT_NAME=HevcDecoder -sENVIRONMENT=worker,node -sFILESYSTEM=0 \
    -sDYNAMIC_EXECUTION=0 -sALLOW_MEMORY_GROWTH=1 -sMAXIMUM_MEMORY=1073741824 \
    -sEXPORTED_FUNCTIONS='["_malloc","_free"]' -o hevc-codec.js
sed 's/[[:blank:]]*$//' hevc-codec.js > "$out/hevc-codec.js"
gzip -9nc hevc-codec.wasm > "$out/hevc-codec.wasm.gz"
sha256sum "$out/hevc-codec.js" "$out/hevc-codec.wasm.gz"
