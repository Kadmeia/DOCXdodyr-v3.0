#!/bin/sh
# Генерирует крошечные синтетические медиафайлы (синус 440 Гц, 1 с) для тестов
# сайдкара docxdodyr-audio: по одному файлу на расширение из списка входов.
# Готовые файлы закоммичены; скрипт нужен только чтобы воспроизвести их.
#
# Нужен локальный ffmpeg с энкодерами (переменная FFMPEG, по умолчанию ffmpeg из
# PATH или /opt/homebrew/bin/ffmpeg). Сборка ffmpeg для дистрибутива энкодеров,
# кроме pcm, не содержит и для генерации не годится.
#
# Чего нет (энкодера нет в использованном ffmpeg, файл не создаётся):
#   amr  - нет энкодера AMR (libopencore_amrnb / libvo_amrwbenc): synthetic.amr
#          собирается вручную из байтов (см. ниже) и звука не содержит осмысленного.
# Особенности:
#   - ogg/oga/webm - Vorbis (встроенный экспериментальный энкодер, -strict -2,
#     только стерео);
#   - opus - Ogg Opus (libopus); symphonia его не читает, путь ffmpeg;
#   - wma - WMA v2 в контейнере ASF; symphonia не читает, путь ffmpeg;
#   - ts/mts/m2ts - AAC в MPEG-TS; symphonia не читает, путь ffmpeg;
#   - sine_heaac.m4a - HE-AAC (SBR); энкодера в ffmpeg нет, берётся afconvert
#     (macOS). Если afconvert недоступен, файл не создаётся;
#   - silent_video.mp4 - только видеодорожка (проверка «нет звука»).
set -eu

HERE=$(cd "$(dirname "$0")" && pwd)
FFMPEG=${FFMPEG:-}
if [ -z "$FFMPEG" ]; then
    if command -v ffmpeg >/dev/null 2>&1; then
        FFMPEG=$(command -v ffmpeg)
    else
        FFMPEG=/opt/homebrew/bin/ffmpeg
    fi
fi

cd "$HERE"
SRC="sine=frequency=440:duration=1:sample_rate=44100"
FF="$FFMPEG -hide_banner -nostdin -v error -y -f lavfi -i $SRC -ac 1"

make() { # make <имя> <аргументы ffmpeg>
    out=$1
    shift
    if $FF "$@" "$out"; then
        echo "ok   $out"
    else
        echo "SKIP $out (нет энкодера)" >&2
        rm -f "$out"
    fi
}

make sine.wav -c:a pcm_s16le
make sine.mp3 -c:a libmp3lame -b:a 32k
make sine.m4a -c:a aac -b:a 32k
make sine.aac -c:a aac -b:a 32k -f adts
make sine.flac -c:a flac
make sine.ogg -ac 2 -c:a vorbis -strict -2 -b:a 32k
make sine.oga -ac 2 -c:a vorbis -strict -2 -b:a 32k -f ogg
make sine.opus -c:a libopus -b:a 24k
make sine.wma -c:a wmav2 -b:a 32k
make sine.3gp -c:a aac -b:a 32k
make sine.mp4 -c:a aac -b:a 32k
make sine.m4v -c:a aac -b:a 32k -f mp4
make sine.mov -c:a aac -b:a 32k
make sine.mkv -c:a aac -b:a 32k
make sine.webm -ac 2 -c:a vorbis -strict -2 -b:a 32k
make sine.avi -c:a libmp3lame -b:a 32k
make sine.ts -c:a aac -b:a 32k -f mpegts
make sine.mts -c:a aac -b:a 32k -f mpegts
make sine.m2ts -c:a aac -b:a 32k -f mpegts

# AMR-NB: 50 кадров по 20 мс (режим 4,75 кбит/с: байт заголовка 0x04 и 12 байт данных).
# Это не синус, а синтетический набор байтов; нужен, чтобы проверить запасной путь ffmpeg.
{
    printf '#!AMR\n'
    i=0
    while [ $i -lt 50 ]; do
        printf '\004\125\125\125\125\125\125\125\125\125\125\125\125'
        i=$((i + 1))
    done
} >synthetic.amr
echo "ok   synthetic.amr"

# Видео без звука.
if $FFMPEG -hide_banner -nostdin -v error -y -f lavfi -i "color=c=gray:s=16x16:r=5:d=1" \
    -c:v mpeg4 -q:v 10 silent_video.mp4; then
    echo "ok   silent_video.mp4"
else
    echo "SKIP silent_video.mp4 (нет энкодера mpeg4)" >&2
fi

# HE-AAC (R13): контейнер сообщает длительность с учётом SBR-задержки.
if command -v afconvert >/dev/null 2>&1; then
    tmp=$(mktemp -d)
    $FFMPEG -hide_banner -nostdin -v error -y -f lavfi -i "$SRC" -ac 2 "$tmp/s.wav"
    afconvert -f m4af -d aach -b 32000 "$tmp/s.wav" sine_heaac.m4a
    rm -rf "$tmp"
    echo "ok   sine_heaac.m4a"
else
    echo "SKIP sine_heaac.m4a (нет afconvert)" >&2
fi
