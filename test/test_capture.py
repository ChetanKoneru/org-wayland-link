"""Desktop-independent tests; no live clipboard, windows, or Emacs buffers."""

import base64
from contextlib import nullcontext, redirect_stdout
import io
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import org_wayland_link as capture


class Node:
    def __init__(self, name="", states=(), url=None, ranges=None, text=None, role=0):
        self.name, self.states, self.url = name, set(states), url
        self.ranges, self.value, self.role = ranges, text, role
        self.parent, self.items, self.embeds, self.matches = None, [], {}, None
        self.identity = id(self)
        self.on_refresh = lambda: None

    def add(self, *nodes):
        for node in nodes:
            node.parent = self
            self.items.append(node)
        return self

    def children(self): return self.items
    def has_state(self, state): return state in self.states
    def document_url(self): return self.url
    def selection_ranges(self): return self.ranges
    def embedded(self, offset): return self.embeds.get(offset)
    def text(self, start=0, end=-1): return self.value
    def focused(self): return self.matches
    def refresh(self): self.on_refresh()


class Desktop:
    def __init__(self, *apps): self.root = Node().add(*apps)
    def desktop(self): return self.root


def fixture(selection="Hello λ", application="Any application"):
    content = Node("A document", states=[capture.SHOWING, capture.FOCUSED],
                   url="https://example.test/page?q=1#anchor",
                   ranges=[(0, len(selection), selection)] if selection else [])
    frame = Node("A window", states=[capture.ACTIVE, capture.SHOWING]).add(content)
    frame.matches = [content]
    app = Node(application).add(frame)
    return Desktop(app), frame, content


class CaptureTests(unittest.TestCase):
    def test_application_list_reads_registration_names_only(self):
        api = Desktop(Node("Vivaldi"), Node("Firefox λ"), Node("Vivaldi"))
        for app in api.root.items:
            app.children = lambda: self.fail("Application listing read window content")
            app.has_state = lambda _: self.fail("Application listing read focus")
        self.assertEqual(["Firefox λ", "Vivaldi"], capture.application_names(api))

    def test_application_list_is_bounded(self):
        api = Desktop(Node("Browser"))
        with patch.object(capture.time, "monotonic", side_effect=[0, 3]):
            with self.assertRaisesRegex(capture.CaptureError, "limit"):
                capture.application_names(api)

    def test_list_apps_cli_does_not_start_capture_or_emacs(self):
        output = io.StringIO()
        with patch.object(capture.sys, "platform", "linux"), \
             patch.object(capture, "Atspi", return_value=nullcontext(Desktop(Node("AppImage browser"), Node("Flatpak browser")))) as atspi, \
             patch.object(capture, "snapshot", side_effect=AssertionError("Read source content")), \
             patch.object(capture, "send_to_emacs", side_effect=AssertionError("Contacted Emacs")), \
             redirect_stdout(output):
            self.assertEqual(0, capture.main(["--list-apps"]))
        self.assertEqual(["AppImage browser", "Flatpak browser"], json.loads(output.getvalue()))
        atspi.assert_called_once_with()

    def test_url_and_unicode_selection_for_any_application_name(self):
        for name in ("Firefox", "Microsoft Edge", "Brave", "Vivaldi", "An unknown app"):
            api, _, _ = fixture(application=name)
            value = capture.snapshot(api)
            self.assertEqual(("selected", "Hello λ", name),
                             (value["selection"], value["text"], value["application"]))
            self.assertIn("#anchor", value["url"])

    def test_url_only_does_not_read_selection(self):
        api, _, content = fixture()
        content.selection_ranges = lambda: self.fail("Read selection in URL-only mode")
        self.assertEqual("none", capture.snapshot(api, url_only=True)["selection"])

    def test_no_selection_and_unsupported_text_are_distinguished(self):
        api, _, content = fixture(selection="")
        self.assertEqual("none", capture.snapshot(api)["selection"])
        content.ranges = None
        self.assertEqual("unavailable", capture.snapshot(api)["selection"])

    def test_generic_selected_text_without_a_url(self):
        api, _, content = fixture()
        content.url = None
        result = capture.snapshot(api)
        self.assertEqual("", result["url"])
        self.assertEqual("A window", result["title"])

    def test_no_content_and_no_url_is_an_error(self):
        api, _, content = fixture(selection="")
        content.url = None
        with self.assertRaisesRegex(capture.CaptureError, "neither"):
            capture.snapshot(api)

    def test_focused_field_without_selection_does_not_reuse_page_selection(self):
        api, frame, content = fixture()
        field = Node("Search", states=[capture.FOCUSED, capture.SHOWING], ranges=[], role=capture.ENTRY)
        content.add(field)
        frame.matches = [content, field]
        self.assertEqual("none", capture.snapshot(api)["selection"])

    def test_parent_document_selection_includes_all_selected_paragraphs(self):
        api, frame, content = fixture(selection="First paragraph\nSecond paragraph")
        paragraph = Node(states=[capture.FOCUSED], ranges=[(0, 5, "First")])
        content.add(paragraph)
        frame.matches = [paragraph]
        self.assertEqual("First paragraph\nSecond paragraph", capture.snapshot(api)["text"])
        paragraph.ranges = []
        self.assertEqual("First paragraph\nSecond paragraph", capture.snapshot(api)["text"])

    def test_password_text_is_not_read(self):
        api, frame, content = fixture()
        field = Node("Password", states=[capture.FOCUSED], role=capture.PASSWORD_TEXT)
        field.selection_ranges = lambda: self.fail("Read a password field")
        content.add(field)
        frame.matches = [field]
        result = capture.snapshot(api)
        self.assertEqual(("unavailable", ""), (result["selection"], result["text"]))

    def test_hypertext_expands_only_the_selected_ranges(self):
        api, _, content = fixture(selection="A \ufffc Z")
        link = Node(ranges=[(2, 5, "art")], text="partial")
        content.embeds[2] = link
        self.assertEqual("A art Z", capture.snapshot(api)["text"])
        self.assertNotIn("\ufffc", capture.snapshot(api)["text"])

    def test_unreadable_embedded_object_is_reported(self):
        api, _, _ = fixture(selection="A \ufffc Z")
        with self.assertRaisesRegex(capture.CaptureError, "no readable text"):
            capture.snapshot(api)

    def test_focus_change_rejects_snapshot(self):
        api, frame, _ = fixture()
        frame.on_refresh = lambda: frame.states.discard(capture.ACTIVE)
        with self.assertRaisesRegex(capture.CaptureError, "changed"):
            capture.snapshot(api)

    def test_same_window_focus_document_and_selection_changes_are_rejected(self):
        for change, message in (("focus", "focused object"), ("url", "document"), ("selection", "selection")):
            with self.subTest(change=change):
                api, frame, content = fixture()
                def mutate():
                    if change == "focus":
                        other = Node(states=[capture.FOCUSED], ranges=[])
                        frame.add(other)
                        frame.matches = [other]
                    elif change == "url":
                        content.url = "https://changed.test"
                    else:
                        content.ranges = []
                frame.on_refresh = mutate
                with self.assertRaisesRegex(capture.CaptureError, message):
                    capture.snapshot(api)

    def test_unrelated_focused_objects_are_rejected(self):
        api, frame, _ = fixture()
        other = Node(states=[capture.FOCUSED])
        frame.add(other)
        frame.matches.append(other)
        with self.assertRaisesRegex(capture.CaptureError, "unrelated"):
            capture.snapshot(api)

    def test_selection_across_embedded_paragraphs_preserves_middle_text(self):
        api, _, content = fixture(selection="\ufffc\n\ufffc\n\ufffc")
        content.embeds = {0: Node(ranges=[(6, 10, "tail")]),
                          2: Node(text="Entire middle paragraph"),
                          4: Node(ranges=[(0, 4, "head")])}
        self.assertEqual("tail\nEntire middle paragraph\nhead", capture.snapshot(api)["text"])

    def test_slow_call_exhausts_budget_before_next_capture_stage(self):
        api, frame, _ = fixture()
        clock = [0.0]
        original = frame.has_state
        def delayed(state):
            clock[0] += 3
            return original(state)
        frame.has_state = delayed
        with patch.object(capture.time, "monotonic", side_effect=lambda: clock[0]):
            with self.assertRaisesRegex(capture.CaptureError, "limit"):
                capture.snapshot(api)

    def test_active_window_must_be_unambiguous(self):
        api, _, _ = fixture()
        api.root.add(Node("Other app").add(Node(states=[capture.ACTIVE])))
        with self.assertRaisesRegex(capture.CaptureError, "unambiguous"):
            capture.snapshot(api)

    def test_hidden_document_is_not_used_as_source(self):
        api, frame, content = fixture()
        field = Node("Address bar", states=[capture.FOCUSED, capture.SHOWING], ranges=[], role=capture.ENTRY)
        frame.add(field, Node("Hidden", url="https://hidden.test"))
        frame.matches = [field]
        self.assertEqual(content.url, capture.snapshot(api)["url"])

    def test_multiple_visible_documents_without_focused_document_are_ambiguous(self):
        api, frame, _ = fixture()
        frame.matches = [frame]
        frame.add(Node("Other doc", states=[capture.SHOWING], url="https://other.test"))
        with self.assertRaisesRegex(capture.CaptureError, "Several"):
            capture.snapshot(api)

    def test_fallback_focus_traversal_is_bounded_and_handles_cycles(self):
        api, frame, _ = fixture()
        frame.matches = None
        self.assertEqual("selected", capture.snapshot(api)["selection"])
        frame.items = [frame]
        self.assertEqual([], capture.focus_path(frame, capture.Budget(nodes=8)))
        with self.assertRaisesRegex(capture.CaptureError, "limit"):
            capture.focus_path(frame, capture.Budget(nodes=0))

    def test_malicious_url_is_rejected(self):
        for url in ("javascript:alert(1)", "https://example.test/\nfile", "elisp:(delete-file)", "https://[broken", "https:missing-host"):
            api, _, content = fixture()
            content.url = url
            with self.assertRaisesRegex(capture.CaptureError, "unsupported"):
                capture.snapshot(api)

    def test_emacs_transport_is_shell_free_and_separates_warnings(self):
        api, _, _ = fixture(selection='\"(message \"oops\") λ')
        value = capture.snapshot(api)
        response = subprocess.CompletedProcess([], 0, "(org-wayland-link-queued)\n", "warning\n")
        with patch.object(capture.subprocess, "run", return_value=response) as run:
            capture.send_to_emacs(value, "/path with spaces/emacsclient")
        args = run.call_args.args[0]
        self.assertEqual("/path with spaces/emacsclient", args[0])
        self.assertNotIn(value["text"], args[-1])
        encoded = capture.encode_snapshot(value)
        self.assertEqual(value, json.loads(base64.b64decode(encoded)))
        self.assertIn(encoded, args[-1])
        self.assertFalse(run.call_args.kwargs.get("shell", False))

    def test_transport_load_capture_and_connection_failures_are_errors(self):
        value = {"text": "fixture"}
        for code, reply in ((1, ""), (0, '(org-wayland-link-error "Cannot load")'), (0, "unexpected")):
            response = subprocess.CompletedProcess([], code, reply, "")
            with patch.object(capture.subprocess, "run", return_value=response):
                with self.assertRaises(capture.CaptureError):
                    capture.send_to_emacs(value, "emacsclient")
        with patch.object(capture.subprocess, "run", side_effect=subprocess.TimeoutExpired("client", 5)):
            with self.assertRaisesRegex(capture.CaptureError, "five seconds"):
                capture.send_to_emacs(value, "emacsclient")

    def test_oversize_payload_is_rejected_not_truncated(self):
        with self.assertRaisesRegex(capture.CaptureError, "64 KiB"):
            capture.encode_snapshot({"text": "λ" * 40000})


if __name__ == "__main__":
    unittest.main()
