#!/usr/bin/env bash
# Build the minimal LGPL ffmpeg that ships with the audio tab.
#
#   build_ffmpeg.sh --target macos-arm64|macos-x86_64|windows-x64 [--out DIR] [--work DIR]
#                   [--jobs N] [--source-archive FILE] [--dry-run]
#
# The source tarball is pinned by version and SHA-256 below; a download or a supplied
# archive that does not match is refused. The result is DIR/<target>/ffmpeg[.exe] plus
# build.sha256 (build key and binary hash): a later run with the same inputs and an
# intact binary does nothing. macOS targets build natively (the host architecture must
# match); windows-x64 is cross-compiled with mingw-w64 (x86_64-w64-mingw32-gcc).
# --dry-run prints the plan (configure line, build key) without any network or build.
#
# Source release signature, checked once when the pin was set: ffmpeg-7.1.6.tar.xz.asc,
# key FCF986EA15E6E293A5644F10B4322F04D67658D8 (FFmpeg release signing key).
set -euo pipefail

FFMPEG_VERSION=7.1.6
FFMPEG_SHA256=d1406dea139dba8b99409d78222272fe25fe30cc5dad7e11c70874f45e4ed17f
FFMPEG_BASE_URL="${FFMPEG_BASE_URL:-https://ffmpeg.org/releases}"
MACOS_MIN_VERSION=14.0

COMMON_CONFIGURE=(
  --disable-gpl --disable-nonfree --disable-network --disable-autodetect --disable-doc
  --disable-everything --disable-programs --enable-ffmpeg
  --disable-avdevice --disable-swscale --disable-postproc --enable-swresample
  --enable-protocol=file,pipe
  --enable-demuxer=mov,matroska,avi,mpegts,ogg,wav,mp3,flac,aac,asf,amr
  --enable-decoder=aac,aac_fixed,mp3,mp3float,opus,vorbis,flac,alac,ac3,eac3,wmav1,wmav2,amrnb,amrwb,pcm_s16le,pcm_s24le,pcm_s32le,pcm_f32le,pcm_u8,pcm_s16be,pcm_alaw,pcm_mulaw
  --enable-parser=aac,mpegaudio,ac3,opus,vorbis,flac
  --enable-encoder=pcm_s16le --enable-muxer=wav --enable-filter=aresample,aformat,anull
)

die() { echo "build_ffmpeg: $*" >&2; exit 1; }

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then sha256sum "$1" | cut -d' ' -f1
  else shasum -a 256 "$1" | cut -d' ' -f1; fi
}

sha256_text() {
  if command -v sha256sum >/dev/null 2>&1; then printf '%s' "$1" | sha256sum | cut -d' ' -f1
  else printf '%s' "$1" | shasum -a 256 | cut -d' ' -f1; fi
}

TARGET=""
OUT="build-ffmpeg"
WORK=""
JOBS=""
SOURCE_ARCHIVE=""
DRY_RUN=0

while [ $# -gt 0 ]; do
  case "$1" in
    --target) [ $# -ge 2 ] || die "--target needs a value"; TARGET="$2"; shift 2 ;;
    --out) [ $# -ge 2 ] || die "--out needs a value"; OUT="$2"; shift 2 ;;
    --work) [ $# -ge 2 ] || die "--work needs a value"; WORK="$2"; shift 2 ;;
    --jobs) [ $# -ge 2 ] || die "--jobs needs a value"; JOBS="$2"; shift 2 ;;
    --source-archive) [ $# -ge 2 ] || die "--source-archive needs a value"; SOURCE_ARCHIVE="$2"; shift 2 ;;
    --dry-run) DRY_RUN=1; shift ;;
    -h|--help) sed -n '2,15p' "$0"; exit 0 ;;
    *) die "unknown option: $1" ;;
  esac
done

[ -n "$TARGET" ] || die "--target is required (macos-arm64, macos-x86_64, windows-x64)"

EXE=""
EXTRA_CONFIGURE=()
case "$TARGET" in
  macos-arm64|macos-x86_64)
    EXTRA_CONFIGURE=("--extra-cflags=-mmacosx-version-min=${MACOS_MIN_VERSION}"
                     "--extra-ldflags=-mmacosx-version-min=${MACOS_MIN_VERSION}")
    ;;
  windows-x64)
    EXE=".exe"
    EXTRA_CONFIGURE=(--enable-cross-compile --target-os=mingw32 --arch=x86_64
                     --cross-prefix=x86_64-w64-mingw32- --extra-ldflags=-static)
    ;;
  *) die "unknown target: $TARGET (macos-arm64, macos-x86_64, windows-x64)" ;;
esac

# x86 assembly needs nasm or yasm; without them the (audio-only) build is plain C.
if [ "$TARGET" != "macos-arm64" ]; then
  if ! command -v nasm >/dev/null 2>&1 && ! command -v yasm >/dev/null 2>&1; then
    EXTRA_CONFIGURE+=(--disable-x86asm)
  fi
fi

CONFIGURE_LINE="${COMMON_CONFIGURE[*]} ${EXTRA_CONFIGURE[*]}"
BUILD_KEY="$(sha256_text "ffmpeg=${FFMPEG_VERSION}
source=${FFMPEG_SHA256}
target=${TARGET}
configure=${CONFIGURE_LINE}")"

DEST="${OUT}/${TARGET}"
BINARY="${DEST}/ffmpeg${EXE}"
STAMP="${DEST}/build.sha256"

if [ "$DRY_RUN" -eq 1 ]; then
  echo "ffmpeg ${FFMPEG_VERSION} source sha256 ${FFMPEG_SHA256}"
  echo "target: ${TARGET}"
  echo "configure: ${CONFIGURE_LINE}"
  echo "build key: ${BUILD_KEY}"
  exit 0
fi

# Skip when the stamp matches these inputs and the binary is the one that was stamped.
if [ -f "$STAMP" ] && [ -f "$BINARY" ]; then
  stamped_key="$(sed -n '1p' "$STAMP")"
  stamped_binary="$(sed -n '2p' "$STAMP")"
  if [ "$stamped_key" = "$BUILD_KEY" ] && [ "$stamped_binary" = "$(sha256_of "$BINARY")" ]; then
    echo "ffmpeg ${FFMPEG_VERSION} for ${TARGET} is up to date: ${BINARY}"
    exit 0
  fi
fi

if [ -z "$WORK" ]; then WORK="$(mktemp -d "${TMPDIR:-/tmp}/ffmpeg-build.XXXXXX")"; CLEAN_WORK=1; else mkdir -p "$WORK"; CLEAN_WORK=0; fi
cleanup() { if [ "$CLEAN_WORK" -eq 1 ]; then rm -rf "$WORK"; fi; }
trap cleanup EXIT

ARCHIVE_NAME="ffmpeg-${FFMPEG_VERSION}.tar.xz"
if [ -n "$SOURCE_ARCHIVE" ]; then
  [ -f "$SOURCE_ARCHIVE" ] || die "source archive not found: $SOURCE_ARCHIVE"
  ARCHIVE="$SOURCE_ARCHIVE"
  [ "$(sha256_of "$ARCHIVE")" = "$FFMPEG_SHA256" ] || die "source archive does not match the pinned SHA-256: $ARCHIVE"
else
  ARCHIVE="${WORK}/${ARCHIVE_NAME}"
  if [ -f "$ARCHIVE" ] && [ "$(sha256_of "$ARCHIVE")" != "$FFMPEG_SHA256" ]; then rm -f "$ARCHIVE"; fi
  if [ ! -f "$ARCHIVE" ]; then
    curl --fail --silent --show-error --location --retry 3 --output "${ARCHIVE}.part" "${FFMPEG_BASE_URL}/${ARCHIVE_NAME}" \
      || { rm -f "${ARCHIVE}.part"; die "download failed: ${FFMPEG_BASE_URL}/${ARCHIVE_NAME}"; }
    if [ "$(sha256_of "${ARCHIVE}.part")" != "$FFMPEG_SHA256" ]; then
      rm -f "${ARCHIVE}.part"
      die "downloaded source does not match the pinned SHA-256 (${ARCHIVE_NAME})"
    fi
    mv "${ARCHIVE}.part" "$ARCHIVE"
  fi
fi

HOST_ARCH="$(uname -m)"
case "$TARGET" in
  macos-arm64) [ "$(uname -s)" = "Darwin" ] && [ "$HOST_ARCH" = "arm64" ] || die "macos-arm64 builds on an Apple silicon Mac" ;;
  macos-x86_64) [ "$(uname -s)" = "Darwin" ] && [ "$HOST_ARCH" = "x86_64" ] || die "macos-x86_64 builds on an Intel Mac" ;;
  windows-x64) command -v x86_64-w64-mingw32-gcc >/dev/null 2>&1 || die "x86_64-w64-mingw32-gcc (mingw-w64) is required" ;;
esac

SRC="${WORK}/src"
rm -rf "$SRC"
mkdir -p "$SRC"
tar -xJf "$ARCHIVE" -C "$SRC" --strip-components=1

if [ -z "$JOBS" ]; then JOBS="$(getconf _NPROCESSORS_ONLN 2>/dev/null || echo 2)"; fi

(
  cd "$SRC"
  ./configure ${CONFIGURE_LINE}
  make -j"$JOBS"
)

BUILT="${SRC}/ffmpeg${EXE}"
[ -f "$BUILT" ] || die "build produced no ffmpeg${EXE}"

# The licence must be LGPL, never GPL or nonfree (config.h holds the switches for every target).
grep -q '^#define CONFIG_GPL 0' "${SRC}/config.h" || die "built with GPL code"
grep -q '^#define CONFIG_NONFREE 0' "${SRC}/config.h" || die "built with nonfree code"
if [ "$TARGET" != "windows-x64" ]; then
  # The license text is wrapped across lines; join it before matching.
  LICENSE_TEXT="$("$BUILT" -L 2>/dev/null | tr -s '\n ' '  ')"
  case "$LICENSE_TEXT" in
    *"GNU Lesser General Public License"*) ;;
    *) die "ffmpeg -L does not report the LGPL" ;;
  esac
  BUILDCONF="$("$BUILT" -buildconf 2>/dev/null)"
  case "$BUILDCONF" in
    *--enable-gpl*|*--enable-nonfree*) die "ffmpeg -buildconf enables GPL or nonfree" ;;
  esac
fi

mkdir -p "$DEST"
STRIP="strip"
if [ "$TARGET" = "windows-x64" ]; then STRIP="x86_64-w64-mingw32-strip"; fi
cp "$BUILT" "$BINARY"
if [ "$TARGET" = "windows-x64" ]; then "$STRIP" "$BINARY"; else "$STRIP" -x "$BINARY"; fi
chmod 755 "$BINARY"
printf '%s\n' "$CONFIGURE_LINE" > "${DEST}/configuration.txt"
printf '%s\n%s\n' "$BUILD_KEY" "$(sha256_of "$BINARY")" > "$STAMP"
echo "ffmpeg ${FFMPEG_VERSION} for ${TARGET}: ${BINARY}"
