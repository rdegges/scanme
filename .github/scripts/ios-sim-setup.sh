#!/usr/bin/env bash
# Creates a new iPhone simulator for one CI job and prepares it for XCUITest. Each step prints
# what it changed, so the job log shows that the settings took effect. Writes DEST_ID (the UDID)
# to $GITHUB_ENV when that is set. For hosted runners: it changes the new simulator only.
#
#   ios-sim-setup.sh <device-name>
#
# 1. A new device, not one from the runner image, so no earlier boot or test run changed it.
# 2. Keyboard settings, written before the first boot: no autocorrection, capitalization,
#    spelling check, predictions, smart punctuation, or slide to type, and no slide-to-type tip.
#    The keyboard then has less to load, and no tip covers its keys (it covered the keyboard
#    toolbar in hosted runs).
# 3. An explicit boot. `bootstatus -b` waits until the device has finished booting.
# 4. apsd (the push service) is stopped. On hosted runners it cannot get a push certificate
#    ("MobileActivation ... Client is not supported"), so it reconnects to Apple's push server
#    about ten times a second for the whole job. It wrote more than half of the simulator log.
#    The app does not use push notifications.
# 5. The hardware keyboard is detached (sim-hardware-keyboard.m explains why this needs a tool).
#
# A new device still indexes and migrates for minutes after it boots. ios.yml builds the app
# after this script, so the build runs while that work settles.
set -euo pipefail

NAME="${1:?usage: ios-sim-setup.sh <device-name>}"
SCRIPTS="$(cd "$(dirname "$0")" && pwd)"
DEVELOPER_DIR="${DEVELOPER_DIR:-$(xcode-select -p)}"

# The keyboard settings, as <domain> <key> <bool>. The keys and their domains are the ones that
# the keyboard pane of the iOS Settings app (KeyboardSettings.bundle) uses in this runtime. On the
# first boot, a migrator moves the older keyboard keys (the tip and smart punctuation) from
# com.apple.Preferences to com.apple.keyboard.preferences, so they are written there directly.
KEYBOARD_PREFS=(
  com.apple.keyboard.preferences KeyboardAutocorrection false
  com.apple.keyboard.preferences KeyboardAutocapitalization false
  com.apple.keyboard.preferences KeyboardCheckSpelling false
  com.apple.keyboard.preferences KeyboardPeriodShortcut false
  com.apple.keyboard.preferences SmartQuotesEnabled false
  com.apple.keyboard.preferences SmartDashesEnabled false
  com.apple.keyboard.preferences DidShowContinuousPathIntroduction true
  com.apple.keyboard.preferences DidShowGestureKeyboardIntroduction true
  com.apple.keyboard.preferences HWKeyboardAutocorrection false
  com.apple.keyboard.preferences HWKeyboardAutocapitalization false
  com.apple.keyboard.preferences HWKeyboardPeriodShortcut false
  com.apple.keyboard.predictive KeyboardPrediction false
  com.apple.keyboard.predictive KeyboardInlineCompletion false
  com.apple.keyboard.ContinuousPath KeyboardContinuousPathEnabled false
)

log() { printf '%s %s\n' "$(date -u +%H:%M:%S)" "$*"; }

# 1. The newest iOS runtime, and the newest plain "iPhone <number>" device type it supports.
read -r RUNTIME DEVICE_TYPE < <(xcrun simctl list -j runtimes available | jq -r '
  [ .runtimes[] | select(.platform == "iOS" and .isAvailable) ]
  | sort_by(.version | split(".") | map(tonumber)) | last
  | [ .identifier,
      ([ .supportedDeviceTypes[] | select(.name | test("^iPhone [0-9]+$")) ]
       | sort_by(.name | capture("(?<n>[0-9]+)").n | tonumber) | last | .identifier) ]
  | @tsv')
if [ -z "${RUNTIME:-}" ] || [ -z "${DEVICE_TYPE:-}" ] || [ "$DEVICE_TYPE" = "null" ]; then
  echo "::error::No iOS runtime with a plain iPhone device type"; xcrun simctl list runtimes; exit 1
fi
UDID="$(xcrun simctl create "$NAME" "$DEVICE_TYPE" "$RUNTIME")"
DATA="$(xcrun simctl list -j devices | jq -r --arg u "$UDID" '.devices[][] | select(.udid == $u) | .dataPath')"
log "created $NAME $UDID ($DEVICE_TYPE, $RUNTIME)"

# 2. Before the first boot, nothing in the device has read or cached these files.
PREFS="$DATA/Library/Preferences"
mkdir -p "$PREFS"
for ((i = 0; i < ${#KEYBOARD_PREFS[@]}; i += 3)); do
  file="$PREFS/${KEYBOARD_PREFS[i]}.plist"
  [ -f "$file" ] || printf '%s\n' '<?xml version="1.0" encoding="UTF-8"?>' \
    '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">' \
    '<plist version="1.0"><dict/></plist>' > "$file"
  plutil -replace "${KEYBOARD_PREFS[i + 1]}" -bool "${KEYBOARD_PREFS[i + 2]}" "$file"
done

# 3. `bootstatus` prints a progress line every second; keep the first and the last lines.
log "booting"
xcrun simctl boot "$UDID"
xcrun simctl bootstatus "$UDID" -b | awk 'NR <= 2 { print } { last = $0 } END { print last }'
log "booted; load average $(sysctl -n vm.loadavg)"

# 4. bootout stops apsd and unloads its job, so a lookup by a client no longer relaunches it.
#    launchctl warns that it prefers user/foreground/ for this job; system/ works and is tested.
xcrun simctl spawn "$UDID" launchctl disable system/com.apple.apsd || true
xcrun simctl spawn "$UDID" launchctl bootout system/com.apple.apsd || true
if xcrun simctl spawn "$UDID" launchctl list | grep 'com\.apple\.apsd$' > /dev/null; then
  echo "::warning::apsd is still loaded in the simulator"
else
  log "apsd: not loaded"
fi

# 5.
TOOL="${RUNNER_TEMP:-${TMPDIR:-/tmp}}/sim-hardware-keyboard"
xcrun clang -fobjc-arc -framework Foundation "$SCRIPTS/sim-hardware-keyboard.m" -o "$TOOL"
if ! "$TOOL" "$UDID" "$DEVELOPER_DIR"; then
  echo "::warning::Could not detach the simulator's hardware keyboard"
fi

# The device's own view of the keyboard settings, after its first-boot migration ran.
for domain in $(printf '%s\n' "${KEYBOARD_PREFS[@]}" | grep '^com\.apple\.' | sort -u); do
  log "keyboard settings in $domain:"
  xcrun simctl spawn "$UDID" defaults read "$domain" 2>&1 \
    | grep -E 'Keyboard|Smart|DidShow' || echo "  (none)"
done

# SIM_READY_AT: ios.yml reads the simulator log from this time on, in the runner's local time.
if [ -n "${GITHUB_ENV:-}" ]; then
  echo "DEST_ID=$UDID" >> "$GITHUB_ENV"
  echo "SIM_READY_AT=$(date '+%Y-%m-%d %H:%M:%S')" >> "$GITHUB_ENV"
fi
log "simulator ready: $UDID"
