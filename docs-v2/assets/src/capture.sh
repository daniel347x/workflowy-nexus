#!/usr/bin/env bash
# Re-make the two-panel pictures in docs-v2/assets/ from their inputs in panels/.
#
#   PANEL_BROWSER="chromium" bash docs-v2/assets/src/capture.sh [picture ...]
#
# PANEL_BROWSER   the headless browser command (required): any Chrome or Chromium that takes
#                 --screenshot, e.g. "chromium", "google-chrome", "chrome-headless-shell", or a wrapper
#                 script ("bash /path/to/wrapper.sh"). --headless and a throwaway --user-data-dir are added.
# PANEL_STAGE     scratch folder for the HTML pages and raw shots (default: a new folder under ${TMPDIR:-/tmp}),
#                 removed afterwards unless PANEL_KEEP_STAGE=1.
# PANEL_FONT_DIR  optional folder of fonts to stage (see FONT_FILES in build_panels.py).
# PANEL_PYTHON    the Python that runs build_panels.py (default python3); give it Pillow to shrink the PNGs.
#
# No network, no Workflowy session, no daemon: every page is a local file built from committed inputs.
set -euo pipefail
here="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
assets="$(cd -- "$here/.." && pwd)"
: "${PANEL_BROWSER:?set PANEL_BROWSER to a headless Chrome/Chromium command}"
python="${PANEL_PYTHON:-python3}"
stage="${PANEL_STAGE:-$(mktemp -d "${TMPDIR:-/tmp}/panels-XXXXXX")}"
mkdir -p -- "$stage/shots"

if [[ $# -eq 0 ]]; then
  mapfile -t pictures < <(cd "$here/panels" && ls -- *.json | sed 's/\.json$//')
else
  pictures=("$@")
fi

$python "$here/build_panels.py" --stage "$stage" "${pictures[@]}"

read -r -a browser <<< "$PANEL_BROWSER"
for picture in "${pictures[@]}"; do
  profile="$(mktemp -d "${TMPDIR:-/tmp}/panel-profile-XXXXXX")"
  "${browser[@]}" --headless --disable-gpu --no-first-run --no-default-browser-check --hide-scrollbars \
    --user-data-dir="$profile" --window-size=1280,720 --force-device-scale-factor=2 \
    --virtual-time-budget=4000 --screenshot="$stage/shots/$picture.png" "file://$stage/$picture.html" \
    >"$stage/shots/$picture.log" 2>&1 || { cat "$stage/shots/$picture.log" >&2; rm -rf -- "$profile"; exit 1; }
  rm -rf -- "$profile"
  [[ -s "$stage/shots/$picture.png" ]] || { echo "no screenshot for $picture" >&2; exit 1; }
done

pngs=()
for picture in "${pictures[@]}"; do pngs+=("$stage/shots/$picture.png"); done
$python "$here/build_panels.py" --optimize "${pngs[@]}" || echo "optimizing skipped" >&2
for picture in "${pictures[@]}"; do
  cp -- "$stage/shots/$picture.png" "$assets/$picture.png"
  echo "$assets/$picture.png"
done
[[ "${PANEL_KEEP_STAGE:-0}" == 1 ]] || rm -rf -- "$stage"
