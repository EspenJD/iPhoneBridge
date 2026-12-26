"""Decode the phone's PNG encoder output independently and compare every pixel."""
from pathlib import Path
import random
import shutil
import subprocess
import tempfile
import unittest

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
ROTATION = {1: Image.Transpose.ROTATE_270, 2: Image.Transpose.ROTATE_180, 3: Image.Transpose.ROTATE_90}


class StillPNGTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not shutil.which("clang++"):
            raise unittest.SkipTest("clang++ unavailable")
        cls.work = tempfile.TemporaryDirectory()
        cls.binary = cls.build("still-png-harness", "undefined")

    @classmethod
    def build(cls, name, sanitizers):
        binary = Path(cls.work.name) / name
        subprocess.run(["clang++", "-std=c++20", "-O2", "-Wall", "-Wextra", "-Werror", "-pthread",
                        f"-fsanitize={sanitizers}", "-fno-sanitize-recover=all",
                        "-D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_DEBUG",
                        "-I", str(ROOT / "device/include"), str(ROOT / "tests/still_png_harness.cpp"),
                        "-lz", "-o", str(binary)], check=True, timeout=60)
        return binary

    @classmethod
    def tearDownClass(cls):
        cls.work.cleanup()

    def check(self, image, padding=0, binary=None):
        width, height = image.size
        packed = image.tobytes("raw", "BGRX")
        # Capture rows are padded; poison the padding and alpha so a leak changes pixels.
        rows = b"".join(packed[y * width * 4:(y + 1) * width * 4] + b"\xa5" * padding for y in range(height))
        raw, png = Path(self.work.name) / "raw", Path(self.work.name) / "png"
        raw.write_bytes(rows)
        for turns in range(4):
            with self.subTest(size=image.size, turns=turns):
                subprocess.run([str(binary or self.binary), str(raw), str(png), str(width), str(height),
                                str(width * 4 + padding), str(turns)], check=True, timeout=30)
                with Image.open(png) as decoded:
                    decoded.load()
                    self.assertEqual((decoded.mode, decoded.info.get("srgb")), ("RGB", 0))
                    expected = image.transpose(ROTATION[turns]) if turns else image
                    self.assertEqual(decoded.size, expected.size)
                    self.assertEqual(decoded.tobytes(), expected.tobytes())

    def test_noise_at_vector_and_stripe_boundaries(self):
        source = random.Random(7)
        for width, height in ((1, 1), (2, 3), (15, 12), (16, 13), (17, 11), (33, 50), (64, 200)):
            image = Image.frombytes("RGB", (width, height), source.randbytes(width * height * 3))
            self.check(image, padding=(-width * 4) % 64)

    def test_no_memory_error_under_address_sanitizer(self):
        # Xcode 26.3's runtime deadlocks before main on newer macOS, whatever the program does.
        empty = Path(self.work.name) / "empty"
        subprocess.run(["clang++", "-x", "c++", "-fsanitize=address", "-o", str(empty), "-"],
                       input=b"int main() {}", check=True, timeout=60)
        try:
            subprocess.run([str(empty)], check=True, timeout=10)
        except subprocess.TimeoutExpired:
            self.skipTest("This toolchain's AddressSanitizer cannot start any program on this macOS")
        binary = self.build("still-png-address-harness", "undefined,address")
        source = random.Random(11)
        for width, height in ((1, 1), (17, 11), (64, 200)):
            image = Image.frombytes("RGB", (width, height), source.randbytes(width * height * 3))
            self.check(image, padding=(-width * 4) % 64, binary=binary)

    def test_smooth_flat_and_repeating_content(self):
        gradient = Image.linear_gradient("L").resize((117, 253))
        radial = Image.radial_gradient("L").resize((117, 253))
        self.check(Image.merge("RGB", (gradient, radial, gradient.transpose(Image.Transpose.ROTATE_180))), 44)
        self.check(Image.new("RGB", (117, 253), (255, 0, 128)), 44)
        self.check(Image.merge("RGB", (radial, radial, radial)), 44)


if __name__ == "__main__":
    unittest.main()
