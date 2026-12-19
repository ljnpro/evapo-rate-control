"""Keep the OS file picker in its own Qt process while running every bridge test."""
import subprocess
import sys
import unittest


def flatten(suite):
    for test in suite:
        if isinstance(test, unittest.TestSuite):
            yield from flatten(test)
        else:
            yield test


def main():
    suite = unittest.defaultTestLoader.loadTestsFromName("test_native")
    picker = "test_native.NativeBridgeTests.test_export_dialog_is_nonmodal_and_does_not_block_stop"
    ids = [test.id() for test in flatten(suite)]
    if picker not in ids:
        raise RuntimeError("Update the isolated file picker test name.")
    others = [name for name in ids if name != picker]
    for tests in [[picker], others]:
        subprocess.run([sys.executable, "-B", "-X", "faulthandler", "-m", "unittest", "-v", *tests],
                       timeout=120, check=True)


if __name__ == "__main__":
    main()
