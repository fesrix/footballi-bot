#!/usr/bin/env bash
set -euo pipefail

verify_pair() {
  local directory="$1" tool executable version
  for tool in ffmpeg ffprobe; do
    executable="$(command -v "${directory}${tool}")" || return 1
    version="$(timeout -k 2s 10s "$executable" -version 2>&1)" || return 1
    [[ "$version" == "$tool version "* ]] || return 1
    printf '%s (%s)\n' "${version%%$'\n'*}" "$executable"
  done
}

if [[ "${1:-}" != --reinstall ]] && verify_pair ""; then
  exit 0
fi

echo "Installing FFmpeg and FFprobe from the Ubuntu package repositories."
apt_options=(-o Acquire::Retries=2 -o Acquire::http::Timeout=10 -o Acquire::https::Timeout=10)
if ! sudo -n timeout -k 5s 60s apt-get "${apt_options[@]}" update ||
   ! sudo -n timeout -k 5s 105s apt-get "${apt_options[@]}" install -y --reinstall --no-install-recommends ffmpeg; then
  echo "::error::Could not install Ubuntu's ffmpeg package."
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
