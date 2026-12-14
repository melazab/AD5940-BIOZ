"""Run with python3 -m unittest discover -s gui -p 'test_*.py'."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import main


class FlashTargetTests(unittest.TestCase):
    def test_linux_enumerates_both_boards_and_partition_serial(self):
        devices = {"blockdevices": [
            {"name": "/dev/sda", "label": "DAPLINK", "serial": "aaaa",
             "mountpoint": "/media/board a"},
            {"name": "/dev/sdb", "serial": "bbbb", "children": [
                {"name": "/dev/sdb1", "label": "DAPLINK", "mountpoint": None}
            ]},
        ]}
        with patch.object(main.sys, "platform", "linux"), patch.object(
            main.subprocess, "run", return_value=SimpleNamespace(stdout=json.dumps(devices))
        ):
            self.assertEqual(main.list_flash_targets(), [
                main.FlashTarget("/dev/sda", "aaaa", "/media/board a"),
                main.FlashTarget("/dev/sdb1", "bbbb"),
            ])

    def test_identity_survives_device_path_change(self):
        old = main.FlashTarget("/dev/sda", "aaaa")
        moved = main.FlashTarget("/dev/sdc", "aaaa")
        with patch.object(main, "list_flash_targets", return_value=[
            main.FlashTarget("/dev/sda", "bbbb"), moved
        ]):
            self.assertEqual(main.resolve_flash_target(old), moved)

    def test_missing_or_ambiguous_identity_never_falls_back(self):
        chosen = main.FlashTarget("/dev/sda", "aaaa")
        for targets in [[], [main.FlashTarget("/dev/sda", "bbbb")], [chosen, chosen]]:
            with self.subTest(targets=targets), patch.object(
                main, "list_flash_targets", return_value=targets
            ), self.assertRaises(ValueError):
                main.resolve_flash_target(chosen)

    def test_copy_and_reset_only_selected_board(self):
        for selected_index in (0, 1):
            with self.subTest(selected_index=selected_index), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                firmware = root / "measure-2wire-bioz"
                firmware.mkdir()
                binary = "measure_2wire_bioz.bin"
                (firmware / binary).write_bytes(b"firmware")
                targets = []
                for serial in ("aaaa", "bbbb"):
                    mount = root / serial
                    mount.mkdir()
                    (mount / "DETAILS.TXT").write_text(f"Unique ID: {serial}\n")
                    targets.append(main.FlashTarget(f"/dev/{serial}", serial, str(mount)))
                app = SimpleNamespace(_log=Mock())
                with patch.object(main, "PROJECT_ROOT", root), patch.object(
                    main, "list_flash_targets", return_value=targets
                ), patch.object(main.subprocess, "run", return_value=SimpleNamespace(
                    stdout="", stderr="", returncode=0
                )), patch.object(main, "reset_board", return_value=(True, "")) as reset:
                    main.App._build_flash_worker_inner(app, firmware.name, [targets[selected_index]])
                selected = targets[selected_index]
                self.assertEqual((Path(selected.mount) / binary).read_bytes(), b"firmware")
                self.assertFalse((Path(targets[1 - selected_index].mount) / binary).exists())
                reset.assert_called_once_with(selected.serial, firmware)

    def test_openocd_reset_names_probe_before_init(self):
        with patch.object(main.sys, "platform", "win32"), patch.object(
            main.subprocess, "run", return_value=SimpleNamespace(stdout="", stderr="", returncode=0)
        ) as run:
            self.assertEqual(main.reset_board("aaaa", Path("fw")), (True, ""))
        command = run.call_args.args[0]
        self.assertLess(command.index("adapter serial aaaa"), command.index("init"))

    def test_boards_pair_port_and_drive_by_unique_id(self):
        ports = [
            SimpleNamespace(device="/dev/ttyACM1", vid=0x0D28, serial_number="bbbb"),
            SimpleNamespace(device="/dev/ttyACM0", vid=0x0D28, serial_number="aaaa"),
            SimpleNamespace(device="/dev/ttyUSB0", vid=0x0403, serial_number="ftdi"),
            SimpleNamespace(device="/dev/ttyACM2", vid=0x0D28, serial_number="cccc"),
            SimpleNamespace(device="/dev/ttyS0", vid=None, serial_number=None),
        ]
        drives = [main.FlashTarget("/dev/sda", "bbbb", "/media/b"),
                  main.FlashTarget("/dev/sdb", "aaaa")]
        with patch.object(main.sys, "platform", "linux"), patch.object(
            main, "list_flash_targets", return_value=drives
        ), patch.object(main.list_ports, "comports", return_value=ports):
            self.assertEqual(main.list_boards(), [
                main.Board("aaaa", "/dev/ttyACM0", drives[1]),
                main.Board("bbbb", "/dev/ttyACM1", drives[0]),
                main.Board("cccc", "/dev/ttyACM2", None),
                main.Board("", "/dev/ttyUSB0", None),
            ])

    def test_windows_uppercase_port_id_pairs_with_lowercase_drive_id(self):
        # Seen on Windows: pyserial reports the COM port's ID uppercase,
        # DETAILS.TXT has it lowercase -- each board must still be one entry.
        uid = "0600000054164e45000f600706ee0027b4a1000197969900"
        ports = [SimpleNamespace(device="COM3", vid=0x0D28, serial_number=uid.upper())]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "DETAILS.TXT").write_text(f"Unique ID: {uid}\n")
            drive = main.FlashTarget("F:\\", main.read_daplink_serial(tmp), tmp)
        with patch.object(main.sys, "platform", "win32"), patch.object(
            main, "list_flash_targets", return_value=[drive]
        ), patch.object(main.list_ports, "comports", return_value=ports):
            self.assertEqual(main.list_boards(), [main.Board(uid, "COM3", drive)])

    def test_build_flash_uses_current_boards_not_stale_dropdown(self):
        # Board B was listed before its drive was identified ("no flash
        # drive"); the dropdown is locked while connected, so Build & Flash
        # must re-scan instead of skipping B.
        drive_a = main.FlashTarget("/dev/sda", "aaaa")
        drive_b = main.FlashTarget("/dev/sdb", "bbbb")
        stale_b = main.Board("bbbb", "/dev/ttyACM1", None)
        fresh = [main.Board("aaaa", "/dev/ttyACM0", drive_a),
                 main.Board("bbbb", "/dev/ttyACM1", drive_b)]
        for choice, boards in (
            ("All DAPLink boards (2)", {"All DAPLink boards (2)": main.ALL_BOARDS,
                                        fresh[0].label: fresh[0], stale_b.label: stale_b}),
            (stale_b.label, {stale_b.label: stale_b}),
        ):
            with self.subTest(choice=choice):
                app = SimpleNamespace(
                    _log=Mock(), boards=boards,
                    board_var=SimpleNamespace(get=lambda c=choice: c))
                app._selected_boards = lambda a=app: main.App._selected_boards(a)
                with patch.object(main, "list_boards", return_value=fresh):
                    flashed = [b.flash for b in main.App._boards_to_flash(app)]
                expected = [drive_a, drive_b] if choice.startswith("All") else [drive_b]
                self.assertEqual(flashed, expected)

    def test_wrong_mounted_board_rejected_before_copy_or_reset(self):
        app = SimpleNamespace(_log=Mock())
        target = main.FlashTarget("/dev/sda", "aaaa", "/media/board")
        with patch.object(main, "list_flash_targets", return_value=[target]), patch.object(
            main, "read_daplink_serial", return_value="bbbb"
        ), patch.object(main.subprocess, "run", return_value=SimpleNamespace(
            stdout="", stderr="", returncode=0
        )) as run, self.assertRaises(ValueError):
            main.App._build_flash_worker_inner(app, "measure-2wire-bioz", [target])
        self.assertEqual(run.call_count, 1)  # make only

    def _two_boards(self, root):
        firmware = root / "measure-2wire-bioz"
        firmware.mkdir()
        (firmware / "measure_2wire_bioz.bin").write_bytes(b"firmware")
        targets = []
        for serial in ("aaaa", "bbbb"):
            mount = root / serial
            mount.mkdir()
            (mount / "DETAILS.TXT").write_text(f"Unique ID: {serial}\n")
            targets.append(main.FlashTarget(f"/dev/{serial}", serial, str(mount)))
        return firmware, targets

    def test_all_boards_built_once_flashed_and_reset_each(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            firmware, targets = self._two_boards(root)
            app = SimpleNamespace(_log=Mock())
            with patch.object(main, "PROJECT_ROOT", root), patch.object(
                main, "list_flash_targets", return_value=targets
            ), patch.object(main.subprocess, "run", return_value=SimpleNamespace(
                stdout="", stderr="", returncode=0
            )) as run, patch.object(main, "reset_board", return_value=(True, "")) as reset:
                main.App._build_flash_worker_inner(app, firmware.name, targets)
            self.assertEqual(run.call_count, 1)  # one make for both boards
            for target in targets:
                self.assertEqual(
                    (Path(target.mount) / "measure_2wire_bioz.bin").read_bytes(), b"firmware")
            self.assertEqual([c.args[0] for c in reset.call_args_list], ["aaaa", "bbbb"])

    def test_one_failing_board_does_not_stop_the_other(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            firmware, targets = self._two_boards(root)
            (Path(targets[0].mount) / "DETAILS.TXT").write_text("Unique ID: zzzz\n")
            app = SimpleNamespace(_log=Mock())
            with patch.object(main, "PROJECT_ROOT", root), patch.object(
                main, "list_flash_targets", return_value=targets
            ), patch.object(main.subprocess, "run", return_value=SimpleNamespace(
                stdout="", stderr="", returncode=0
            )), patch.object(main, "reset_board", return_value=(True, "")) as reset, \
                    self.assertRaises(ValueError) as caught:
                main.App._build_flash_worker_inner(app, firmware.name, targets)
            self.assertIn("/dev/aaaa", str(caught.exception))
            self.assertFalse((Path(targets[0].mount) / "measure_2wire_bioz.bin").exists())
            self.assertTrue((Path(targets[1].mount) / "measure_2wire_bioz.bin").exists())
            reset.assert_called_once_with("bbbb", firmware)


if __name__ == "__main__":
    unittest.main()
