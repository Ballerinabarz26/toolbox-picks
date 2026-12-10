#!/bin/sh
# Runs the existing bot tests and the Shorts tests together in a scratch folder.
# Usage: ./run_all_tests.sh [path-to-bot-folder]   (default ../toolbox-picks-bot)
set -e
HERE=$(cd "$(dirname "$0")" && pwd)
BOT=${1:-$HERE/../toolbox-picks-bot}
T=$(mktemp -d)
cp "$BOT"/bot.py "$BOT"/init_db.py "$BOT"/test_bot.py "$T"/
cp "$HERE"/youtube_shorts.py "$HERE"/get_youtube_token.py "$HERE"/test_youtube_shorts.py "$T"/
cd "$T" && python3 -m unittest -v test_bot test_youtube_shorts
