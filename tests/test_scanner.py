import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from rfscanner.scanner import Scanner, ScanSettings, Band


class ScannerTests(unittest.IsolatedAsyncioTestCase):
    async def test_usb_loss_preserves_previous_capture(self):
        fake = """import sys
from pathlib import Path
if not 0 <= float(sys.argv[sys.argv.index("-c") + 1]) <= 1:
    raise SystemExit("Crop value outside of 0 to 1.")
if Path('seen').exists():
    print('rtlsdr_read_sync failed with -4', file=sys.stderr)
else:
    Path('seen').touch()
    print('Number of frequency hops: 1', file=sys.stderr)
    print('Dongle bandwidth: 80000Hz', file=sys.stderr)
    print('Downsampling by: 1x', file=sys.stderr)
    print('Tuner gain set to 19.70 dB.', file=sys.stderr)
    print('2026-12-03, 12:00:00, 470000000, 470080000, 20000, 16, -80, -70, -60, -50, -50')
"""
        device = {"connected": True, "model": "Blog V4", "tuner": "R828D", "ranges": [[500_000, 1_766_000_000]]}
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            program = root / "fake.py"
            program.write_text(fake)
            scanner = Scanner(root / "scans", [sys.executable, str(program)])
            with patch("rfscanner.scanner.probe_device", return_value=device):
                run = await scanner.start(ScanSettings(bands=[Band(start=470, end=470.08)], interval=1))
                await scanner.wait()
            self.assertEqual(run.metadata["status"], "error")
            self.assertIn("USB", run.metadata["error"])
            self.assertEqual(run.metadata["effective_gain"], 19.7)
            self.assertEqual(len(run.spectrum.current), 3)
            self.assertEqual(len(scanner.load(run.path.name).spectrum.current), 3)
