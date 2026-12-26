#!/bin/sh
# Draws the images of the README again, in assets/: to run when a message that
# shows in one of them changes. Look at them before committing.
#
#   dev/readme_images.sh
#
# The texts, tables and buttons are the bot's own, from its code and with
# made-up containers (readme_images/screens.py); the chat around them is a
# drawing (readme_images/page.html). The bot runs in Docker, with no network
# once installed and no access to the Docker that runs it. Chrome draws, and on
# a Mac, for the emoji and the typeface to be the ones of an iPhone.
set -eu

ROOT=$(cd "$(dirname "$0")/.." && pwd)
BASE=$(sed -n 's/^ARG BASE_IMAGE=//p' "$ROOT/Dockerfile")
CHROME=${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}
LOGO=https://raw.githubusercontent.com/dgongut/pictures/main/Docker-Controller-Bot/Docker-Controller-Bot.png
IMAGE=dcb-readme-images
[ -x "$CHROME" ] || { echo "Chrome is not in $CHROME: say where in CHROME" >&2; exit 1; }

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"; docker image rm "$IMAGE" >/dev/null 2>&1 || true' EXIT INT TERM

echo "== The bot's screens, on $BASE"
docker build -q -t "$IMAGE" -f - "$ROOT" >/dev/null <<DOCKERFILE
FROM $BASE
RUN apk add --no-cache -q python3 py3-pip py3-paramiko openssh-client tzdata oxipng
COPY requirements.txt /
RUN PIP_BREAK_SYSTEM_PACKAGES=1 PIP_ROOT_USER_ACTION=ignore pip3 install --no-cache-dir -q -r /requirements.txt
DOCKERFILE
docker run --rm --network none -v "$ROOT":/app:ro -v "$WORK":/out -e TZ=Europe/Madrid -e PYTHONDONTWRITEBYTECODE=1 \
	"$IMAGE" python3 -W ignore /app/dev/readme_images/screens.py /out/screens.js >"$WORK/log" 2>&1 || { cat "$WORK/log" >&2; exit 1; }
curl -sSfL -o "$WORK/logo.png" "$LOGO"
cp "$ROOT/dev/readme_images/page.html" "$WORK/"
mkdir "$WORK/images"

# Each with a profile of its own, or two at once would share one and fail.
chrome() {
	name=$1; shift
	"$CHROME" --headless=new --disable-gpu --no-first-run --hide-scrollbars --allow-file-access-from-files \
		--user-data-dir="$WORK/profile-$name" --virtual-time-budget=3000 "$@" "file://$WORK/page.html#$name" 2>/dev/null
}

draw() {
	# The page says its size in its title, once drawn.
	size=$(chrome "$1" --window-size=1280,1400 --dump-dom | sed -n 's/.*<title>\([0-9]*,[0-9]*\)<.*/\1/p')
	[ -n "$size" ] || { echo "$1 could not be drawn" >&2; return 1; }
	chrome "$1" --window-size="$size" --force-device-scale-factor=2 --default-background-color=00000000 \
		--screenshot="$WORK/images/$1.png" >/dev/null
	[ -s "$WORK/images/$1.png" ] && echo "   $1 ($size)"
}

echo "== Drawing"
for name in cover info updates hosts compose schedule per-container; do
	draw "$name-es" &
	es=$!
	draw "$name-en" &
	wait $! && wait $es
done

docker run --rm --network none -v "$WORK/images":/images "$IMAGE" sh -c 'oxipng -q -o 3 --strip safe /images/*.png'
cp "$WORK"/images/*.png "$ROOT/assets/"
echo "== Done, in assets/"
