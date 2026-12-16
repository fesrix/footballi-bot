import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/setup-ffmpeg.sh"


@unittest.skipUnless(shutil.which("timeout") and Path("/bin/bash").exists(), "requires Linux shell tools")
class FfmpegSetupTests(unittest.TestCase):
    def setup_media(self, installed, *, install_succeeds=True, probe_works=True):
        with tempfile.TemporaryDirectory() as temp:
            bin_dir = Path(temp)
            (bin_dir / "timeout").symlink_to(shutil.which("timeout"))
            for tool in installed:
                cmd = f"printf '%s\\n' '{tool} version fixture'"
                if tool == "ffprobe" and not probe_works:
                    cmd = "exit 127"
                (bin_dir / tool).write_text(f"#!/bin/bash\n{cmd}\n")
                (bin_dir / tool).chmod(0o755)
            sudo = bin_dir / "sudo"
            sudo.write_text("""#!/bin/bash
echo "$*" >> "$CALLS"
case " $* " in
  *" update "*) exit 0 ;;
  *" install "*) ;;
  *) exit 2 ;;
esac
if [[ "$INSTALL_SUCCEEDS" == 1 ]]; then
  for tool in ffmpeg ffprobe; do
    printf '#!/bin/bash\necho "%s version installed"\n' "$tool" > "$PATH/$tool"
    /bin/chmod +x "$PATH/$tool"
  done
fi
""")
            sudo.chmod(0o755)
            calls = bin_dir / "calls"
            result = subprocess.run(["/bin/bash", str(SCRIPT)], capture_output=True, text=True,
                                    env={**os.environ, "PATH": temp, "CALLS": str(calls),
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
