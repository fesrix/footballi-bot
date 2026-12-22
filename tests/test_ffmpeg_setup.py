import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/setup-ffmpeg.sh"


@unittest.skipUnless(shutil.which("timeout") and Path("/bin/bash").exists(), "requires Linux shell tools")
class FfmpegSetupTests(unittest.TestCase):
    def setup_media(self, installed, *, install_succeeds=True, probe_works=True, failure="", codec_works=True):
        with tempfile.TemporaryDirectory() as temp:
            bin_dir = Path(temp)
            for command in ("timeout", "mktemp", "rm"):
                (bin_dir / command).symlink_to(shutil.which(command))
            for command, body in (("sleep", 'echo "sleep $1" >> "$CALLS"'),
                                  ("lsb_release", 'echo resolute')):
                (bin_dir / command).write_text("#!/bin/bash\n" + body + "\n")
                (bin_dir / command).chmod(0o755)
            for tool in ("ffmpeg", "ffprobe"):
                fake = bin_dir / (tool + ".fixture")
                fake.write_text("""#!/bin/bash
tool=${0##*/}
if [[ "$1" == -version ]]; then
    echo "$tool version ${origin:-fixture}"
elif [[ "$tool" == ffprobe ]]; then
    printf 'h264\\naac\\n'
elif [[ "$*" == *volumedetect* ]]; then
    echo "max_volume: -22.0 dB" >&2
else
    [[ "$CODEC" == 1 || "$origin" == installed ]]
fi
""")
                if tool in installed:
                    shutil.copy(fake, bin_dir / tool)
                    if tool == "ffprobe" and not probe_works:
                        (bin_dir / tool).write_text("#!/bin/bash\nexit 127\n")
                    (bin_dir / tool).chmod(0o755)
            sudo = bin_dir / "sudo"
            sudo.write_text("""#!/bin/bash
echo "$*" >> "$CALLS"
if [[ "$*" == *sourcelist=* ]]; then
    for arg in "$@"; do
        if [[ "$arg" == Dir::Etc::sourcelist=* ]]; then
            /bin/cat "${arg#*=}" >> "$CALLS"
        fi
    done
    [[ "$FAILURE" != both ]] || exit 100
elif [[ "$FAILURE" == both || "$FAILURE" == index ]]; then
    exit 124
elif [[ "$FAILURE" == download && "$*" == *--download-only* ]]; then
    exit 124
fi
case " $* " in
  *" update "*|*" --download-only "*) exit 0 ;;
  *" --no-download "*) [[ "$FAILURE" != dpkg ]] || exit 100 ;;
  *) exit 2 ;;
esac
if [[ "$INSTALL_SUCCEEDS" == 1 ]]; then
  for tool in ffmpeg ffprobe; do
    { echo '#!/bin/bash'; echo 'origin=installed'; /bin/cat "$PATH/$tool.fixture"; } > "$PATH/$tool"
    /bin/chmod +x "$PATH/$tool"
  done
fi
""")
            sudo.chmod(0o755)
            calls = bin_dir / "calls"
            result = subprocess.run(["/bin/bash", str(SCRIPT)], capture_output=True, text=True,
                                    env={"PATH": temp, "CALLS": str(calls), "FAILURE": failure,
                                         "CODEC": str(int(codec_works)),
                                         "INSTALL_SUCCEEDS": str(int(install_succeeds)), "GITHUB_PATH": ""})
            return result, calls.read_text() if calls.exists() else ""

    def test_usable_pair_skips_install(self):
        result, calls = self.setup_media(["ffmpeg", "ffprobe"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ffprobe version fixture", result.stdout)
        self.assertEqual(calls, "")

    def test_missing_or_broken_ffprobe_runs_bounded_install_and_checks_both(self):
        for installed, probe_works in (([], True), (["ffmpeg"], True), (["ffmpeg", "ffprobe"], False)):
            with self.subTest(installed=installed, probe_works=probe_works):
                result, calls = self.setup_media(installed, probe_works=probe_works)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("apt-get", calls)
                self.assertIn("update", calls)
                self.assertIn("install -y --reinstall --no-install-recommends ffmpeg", calls)
                self.assertIn("ffmpeg version installed", result.stdout)
                self.assertIn("ffprobe version installed", result.stdout)

    def test_missing_pair_after_install_fails_clearly(self):
        result, _ = self.setup_media(["ffmpeg"], install_succeeds=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires working ffmpeg and ffprobe", result.stdout)

    def test_timeout_recovers_once_using_signed_ubuntu_archive(self):
        for failure, limit in (("index", 45), ("download", 90)):
            with self.subTest(failure=failure):
                result, calls = self.setup_media([], failure=failure)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(f"exceeded {limit}s", result.stdout)
                self.assertEqual(calls.count("sleep 4"), 1)
                self.assertEqual(calls.count("--no-download"), 1)
                self.assertIn("signed-by=/usr/share/keyrings/ubuntu-archive-keyring.gpg", calls)
                self.assertIn("https://archive.ubuntu.com/ubuntu resolute-security", calls)
                self.assertNotIn("allow-unauthenticated", calls)
                self.assertIn("Verified H.264", result.stdout)

    def test_exhausted_download_or_failed_install_stops(self):
        result, calls = self.setup_media([], failure="both")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("failed on both repository paths", result.stdout)
        self.assertNotIn("--no-download", calls)
        self.assertEqual(calls.count("apt-get"), 2)
        result, calls = self.setup_media([], failure="dpkg")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("installation failed", result.stdout)
        self.assertEqual(calls.count("--no-download"), 1)
        self.assertNotIn("sleep", calls)

    def test_version_only_pair_without_codecs_is_replaced(self):
        result, calls = self.setup_media(["ffmpeg", "ffprobe"], codec_works=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--download-only", calls)
        self.assertIn("ffmpeg version installed", result.stdout)
