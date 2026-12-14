import logging
import queue
import threading
import unittest
from unittest.mock import Mock,patch
from pathlib import Path

from mediahub.macos_tray import Worker
from mediahub import macos_tray

ROOT=Path(__file__).resolve().parents[1]

class MacTrayTest(unittest.TestCase):
    def test_service_commands_emit_events_without_gui(self):
        supervisor=Mock()
        supervisor.status.return_value={"running":True,"wanted":True}
        logger=logging.getLogger("test.mac.tray")
        worker=Worker(supervisor,logger,True)
        self.assertFalse(worker.submit("arbitrary command"))
        self.assertTrue(worker.submit("restart"))
        self.assertTrue(worker.submit("quit"))
        thread=threading.Thread(target=worker.run)
        thread.start()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        supervisor.start.assert_called_once()
        supervisor.restart.assert_called_once()
        supervisor.stop.assert_called_once()
        events=[]
        while not worker.events.empty():
            events.append(worker.events.get_nowait())
        self.assertIn(("status","运行中"),events)
        self.assertIn(("quit",""),events)

    def test_cocoa_rejects_worker_thread_entry(self):
        errors=queue.Queue()
        def task():
            try:
                macos_tray.run(True)
            except Exception as exc:
                errors.put(exc)
        thread=threading.Thread(target=task)
        thread.start()
        thread.join(3)
        self.assertIsInstance(errors.get_nowait(),RuntimeError)

    def test_bundle_is_accessory_not_terminal_launcher(self):
        build=(ROOT/"packaging"/"build_macos.sh").read_text(encoding="utf-8")
        launcher=(ROOT/"packaging"/"macos-launch.sh").read_text(encoding="utf-8")
        self.assertIn("<key>LSUIElement</key><true/>",build)
        self.assertNotIn("open -a Terminal",launcher)
        self.assertIn('"$PYTHON" "$DEST/launch.py" --tray',launcher)
        self.assertIn("NEEDS_UPDATE",launcher)
        self.assertIn("菜单栏程序未能启动",launcher)
        self.assertIn("desktop-launch.log",launcher)

    def test_native_icon_visibility_and_main_loop(self):
        source=(ROOT/"mediahub"/"macos_tray.py").read_text(encoding="utf-8")
        self.assertIn("setVisible_(True)",source)
        self.assertIn("setTemplate_(True)",source)  # monochrome fallback
        self.assertIn("app.ico",source)
        self.assertIn("setApplicationIconImage_",source)
        self.assertIn("setTemplate_(False)",source)
        self.assertIn("NSRunLoopCommonModes",source)
        self.assertIn("finishLaunching()",source)
