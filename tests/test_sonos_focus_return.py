"""The focus going back to the window behind one of the add-on's dialogs.

NVDA stops all speech when the foreground window changes and names the window
it reaches. In real NVDA that cut the add-on's result ("Renamed...") 35 to 100
ms in (the library scenario's log of 11 November 2026). The owner's poll of
3 December 2026: while the layer is on, the result first and nothing else;
Escape or No says where the user is back.
"""

import os
import sys
import types
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from harness import Session, nvda
from test_sonos_library import STATION, LibraryTest

WINDOW = ["<cut>", "Desktop list", "Recycle Bin not selected 1 of 4"]


class FocusReturn(LibraryTest):
    def setUp(self):
        super().setUp()
        self.play_station()
        self.press("kb:h")

    def rename(self, name="Morning"):
        self.session.responder.text_answer = name
        return self.press("kb:f2")

    def mode(self):
        return self.session.speech_module.getState().speechMode

    def test_the_result_is_not_cut_and_the_window_not_said(self):
        self.assertEqual(self.rename(), "Renamed. Morning, 1 of 1")
        self.assertEqual(self.session.return_focus(), [])
        self.assertEqual(self.mode(), self.session.speech_module.SpeechMode.talk)
        self.assertEqual(self.press("kb:downArrow"), "Morning, 1 of 1")

    def test_a_result_ready_after_the_return_is_said(self):
        # A Sonos favorite or an alarm waits for the speaker, so its result
        # can come once the focus is back.
        self.rename()
        self.session.return_focus()
        plugin = self.session.plugin
        plugin._announce(plugin.generation, "Removed. History is empty.")
        self.assertEqual(self.session.speech.drain(), ["Removed. History is empty."])

    def test_the_whole_return_is_quiet_even_in_two_steps(self):
        # Some windows take the foreground first and the focus a moment later.
        self.rename()
        self.assertEqual(self.session.return_focus(), [])
        self.assertEqual(self.session.return_focus(focus="Text edit"), [])

    def test_escape_in_the_rename_dialog_says_the_entry(self):
        self.session.responder.text_answer = None
        self.assertEqual(self.session.press("kb:f2"), ["Example Radio, 1 of 1"])
        self.assertEqual(self.session.return_focus(), [])

    def test_no_on_remove_says_the_entry(self):
        self.session.responder.message_answer = self.session.wx.NO
        self.assertEqual(self.session.press("kb:delete"), ["Example Radio, 1 of 1"])
        self.assertEqual(self.session.return_focus(), [])

    def test_out_of_the_layer_nvda_speaks_as_usual(self):
        self.rename()
        self.session.press("kb:escape", "kb:escape")
        self.assertEqual(self.session.mode, "off")
        self.assertEqual(self.session.return_focus(), WINDOW)

    def test_a_later_change_of_window_is_said(self):
        self.rename()
        self.session.plugin.returnUntil = 0.0
        self.assertEqual(self.session.return_focus(), WINDOW)

    def test_another_program_coming_in_front_is_said(self):
        self.rename()
        self.assertEqual(self.session.return_focus(other=True), WINDOW)

    def test_a_focus_in_another_process_of_the_same_window_may_come_later(self):
        """A store app's window belongs to one process and what is in it to another."""
        self.rename()
        frame, inside = (types.SimpleNamespace(processID=os.getpid() + n) for n in (1, 2))
        speech = self.session.speech_module
        plugin = self.session.plugin
        plugin.event_foreground(frame, lambda: None)
        plugin.event_gainFocus(frame, lambda: speech.speakMessage("Window"))
        plugin.event_gainFocus(inside, lambda: speech.speakMessage("Inside"))
        self.assertEqual(self.session.speech.drain(), [])
        self.assertNotEqual(self.mode(), speech.SpeechMode.off)

    def test_another_program_in_the_middle_of_the_return_is_said(self):
        self.rename()
        back, other = (types.SimpleNamespace(processID=os.getpid() + n) for n in (1, 2))
        speech = self.session.speech_module
        plugin = self.session.plugin
        plugin.event_foreground(back, lambda: None)
        self.assertEqual(self.mode(), speech.SpeechMode.off)
        plugin.event_foreground(other, lambda: speech.speakMessage("Mail"))
        plugin.event_gainFocus(other, lambda: speech.speakMessage("Inbox"))
        self.assertEqual(self.session.speech.drain(), ["Mail", "Inbox"])

    def test_leaving_the_layer_while_speech_is_held_brings_it_back(self):
        for leave in (lambda plugin: plugin.script_exit(None), lambda plugin: plugin.terminate()):
            self.setUp()
            self.rename()
            obj = types.SimpleNamespace(processID=os.getpid() + 1)
            self.session.plugin.event_foreground(obj, lambda: None)
            self.assertEqual(self.mode(), self.session.speech_module.SpeechMode.off)
            leave(self.session.plugin)
            self.assertEqual(self.mode(), self.session.speech_module.SpeechMode.talk)

    def test_nvda_own_windows_are_said(self):
        self.rename()
        self.assertEqual(self.session.return_focus(own=True), WINDOW)

    def test_a_key_in_the_dialog_expects_the_return(self):
        # In real NVDA the return was once handled before ShowModal gave
        # control back (Escape in the rename dialog): the key starts the wait.
        plugin = self.session.plugin
        plugin.dialogOpen = True
        plugin.returnUntil = 0.0
        self.session.inputCore.decide_executeGesture.decide(nvda.Gesture("kb:escape"))
        self.assertEqual(self.session.return_focus(), [])

    def test_switching_windows_from_the_dialog_is_said(self):
        plugin = self.session.plugin
        plugin.dialogOpen = True
        for key in ("kb:y", "kb:alt+tab"):
            self.session.inputCore.decide_executeGesture.decide(nvda.Gesture(key))
        self.assertEqual(self.session.return_focus(), WINDOW)
        for key in ("kb:windows+d", "kb:windows+tab", "kb:alt+shift+tab", "kb:control+escape"):
            self.session.inputCore.decide_executeGesture.decide(nvda.Gesture("kb:n"))
            self.session.inputCore.decide_executeGesture.decide(nvda.Gesture(key))
            self.assertEqual(plugin.returnUntil, 0.0, key)

    def test_speech_comes_back_without_a_focus_event(self):
        self.rename()
        canceled = []
        obj = types.SimpleNamespace(processID=os.getpid() + 1)
        self.session.plugin.event_foreground(obj, lambda: canceled.append(True))
        self.session.settle()
        self.assertEqual(self.mode(), self.session.speech_module.SpeechMode.talk)
        self.assertEqual(self.press("kb:downArrow"), "Morning, 1 of 1")


class MainLayer(unittest.TestCase):
    def setUp(self):
        self.session = Session()
        self.addCleanup(self.session.close)
        self.session.press("kb:NVDA+shift+control+s")
        self.session.speech.drain()

    def test_escape_in_the_url_dialog_says_sonos(self):
        self.session.responder.text_answer = None
        self.assertEqual(self.session.press("kb:u"), ["Sonos"])
        self.assertEqual(self.session.return_focus(), [])

    def test_escape_in_the_local_files_dialog_says_sonos(self):
        self.session.responder.file_answer = ""
        self.assertEqual(self.session.press("kb:control+f"), ["Sonos"])
        self.assertEqual(self.session.return_focus(), [])

    def test_a_played_url_is_not_cut(self):
        self.session.responder.text_answer = STATION
        heard = self.session.press("kb:u")
        self.assertNotIn("Sonos", heard)
        self.assertEqual(self.session.return_focus(), [])


class Alarms(unittest.TestCase):
    def setUp(self):
        self.session = Session()
        self.addCleanup(self.session.close)
        self.session.alarms_module.reset()
        self.session.press("kb:NVDA+shift+control+s", "kb:a")
        self.session.speech.drain()

    def test_escape_in_the_alarm_dialog_says_the_alarm(self):
        self.session.on_dialog(lambda dialog: False)
        heard = self.session.press("kb:enter")
        self.assertEqual(len(heard), 1)
        self.assertRegex(heard[0], r"^\d\d:\d\d, ")
        self.assertEqual(self.session.return_focus(), [])

    def test_no_on_delete_says_the_alarm(self):
        self.session.responder.message_answer = self.session.wx.NO
        heard = self.session.press("kb:delete")
        self.assertEqual(len(heard), 1)
        self.assertRegex(heard[0], r"^\d\d:\d\d, ")


if __name__ == "__main__":
    unittest.main()
