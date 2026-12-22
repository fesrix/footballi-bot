#!/usr/bin/env bash
set -euo pipefail

work="$(mktemp -d)"
trap 'rm -rf -- "$work"' EXIT

verify_pair() {
  local directory="$1" tool executable version
  for tool in ffmpeg ffprobe; do
    executable="$(command -v "${directory}${tool}")" || return 1
    version="$(timeout -k 2s 10s "$executable" -version 2>&1)" || return 1
    [[ "$version" == "$tool version "* ]] || return 1
    printf '%s (%s)\n' "${version%%$'\n'*}" "$executable"
  done

  # Exercise the actual media path, including AAC decode and the audio filter.
  local sample="$work/test.mp4" streams volume
  timeout -k 2s 10s "${directory}ffmpeg" -nostdin -v error -y \
    -f lavfi -i color=size=64x64:duration=0.3 -f lavfi -i sine=duration=0.3 \
    -c:v libx264 -c:a aac "$sample" || return 1
  streams="$(timeout -k 2s 10s "${directory}ffprobe" -v error -show_entries stream=codec_name \
    -of csv=p=0 "$sample")" || return 1
  [[ "$streams" == $'h264\naac' ]] || return 1
  volume="$(timeout -k 2s 10s "${directory}ffmpeg" -nostdin -hide_banner -xerror -i "$sample" \
    -map 0:a:0 -af volumedetect -f null - 2>&1)" || return 1
  [[ "$volume" =~ max_volume:[[:space:]]-?[0-9]+([.][0-9]+)?[[:space:]]dB ]] || return 1
  echo "Verified H.264, AAC, FFprobe stream detection and decoded audio."
}

if [[ "${1:-}" != --reinstall ]] && verify_pair ""; then
  exit 0
fi

echo "Installing FFmpeg and FFprobe from the Ubuntu package repositories."
apt_options=(-o Acquire::Retries=1 -o Acquire::http::Timeout=12 -o Acquire::https::Timeout=12
             -o Acquire::Languages=none -o APT::Update::Error-Mode=any)
package=(install -y --reinstall --no-install-recommends ffmpeg)

apt_stage() {
  local stage="$1" limit="$2" status
  shift 2
  echo "FFmpeg setup: $stage (limit ${limit}s)"
  if sudo -n timeout -k 5s "${limit}s" apt-get "${apt_options[@]}" "$@"; then
    return 0
  else
    status=$?
  fi
  if [[ "$status" == 124 || "$status" == 137 ]]; then
    echo "::warning::FFmpeg $stage exceeded ${limit}s (exit $status)."
  else
    echo "::warning::FFmpeg $stage failed (exit $status). See apt output above."
  fi
  return 1
}

# Only repeat downloads. Never interrupt dpkg and then retry installation.
if ! apt_stage "runner index refresh" 45 update ||
   ! apt_stage "runner package download" 90 --download-only "${package[@]}"; then
  echo "Retrying once with the official Ubuntu archive after 4 seconds."
  sleep 4
  release="$(lsb_release -sc)"
  case "$release" in
    noble|resolute) ;;
    *) echo "::error::No verified alternate Ubuntu release configured for this runner."; exit 1 ;;
  esac
  # Scope the alternate mirror to these commands. Keep Ubuntu signature checks.
  printf 'deb [signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg] https://archive.ubuntu.com/ubuntu %s main universe restricted multiverse\n' \
    "$release" "$release-updates" "$release-security" > "$work/ubuntu.list"
  apt_options+=(-o "Dir::Etc::sourcelist=$work/ubuntu.list" -o Dir::Etc::sourceparts=-
                -o APT::Get::List-Cleanup=false)
  if ! apt_stage "Ubuntu archive index refresh" 65 update ||
     ! apt_stage "Ubuntu archive package download" 125 --download-only "${package[@]}"; then
    echo "::error::FFmpeg download failed on both repository paths. Bot actions cannot start."
    exit 1
  fi
fi
if ! apt_stage "local package installation" 60 --no-download "${package[@]}"; then
  echo "::error::Ubuntu FFmpeg installation failed after downloading the packages."
  exit 1
fi

hash -r
if [[ "${1:-}" == --reinstall ]]; then
  # CI checks the actual package binaries even if the image has another copy.
  if verify_pair /usr/bin/; then exit 0; fi
elif verify_pair ""; then
  exit 0
elif [[ -n "${GITHUB_PATH:-}" && -n "${RUNNER_TEMP:-}" ]] && verify_pair /usr/bin/; then
  # A broken copy ahead of /usr/bin must not shadow the installed package.
  # Add only these two binaries so the workflow's Python path is unaffected.
  tools_dir="$(mktemp -d "$RUNNER_TEMP/footballi-ffmpeg.XXXXXX")"
  ln -s /usr/bin/ffmpeg /usr/bin/ffprobe "$tools_dir"
  printf '%s\n' "$tools_dir" >> "$GITHUB_PATH"
  exit 0
fi
echo "::error::FFmpeg setup requires working ffmpeg and ffprobe binaries."
exit 1
