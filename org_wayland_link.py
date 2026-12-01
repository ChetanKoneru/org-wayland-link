#!/usr/bin/env python3
"""Capture the active application's accessible selection and document URL."""

import argparse
import base64
from collections import deque
import json
import os
import shutil
import subprocess
import sys
import time
from urllib.parse import urlsplit

from atspi import Atspi, AtspiError

ACTIVE, DEFUNCT, EDITABLE, FOCUSED, SHOWING = 1, 6, 7, 12, 25
ENTRY = 79
PASSWORD_TEXT = 40
MAX_PAYLOAD = 65536


class CaptureError(Exception):
    """A capture could not be completed reliably."""


class Budget:
    """Bound tree walks and remote accessibility calls."""

    def __init__(self, seconds=2.0, nodes=512):
        self.end = time.monotonic() + seconds
        self.remaining = nodes

    def check(self, visit=False):
        if time.monotonic() >= self.end or self.remaining <= 0:
            raise CaptureError("Accessibility search limit reached; try a smaller selection or --timeout 5")
        if visit:
            self.remaining -= 1


def walk(root, budget):
    """Visit visible descendants breadth first, without following cycles."""
    queue, seen = deque([root]), set()
    while queue:
        budget.check(visit=True)
        node = queue.popleft()
        if node.identity in seen:
            continue
        seen.add(node.identity)
        if node.has_state(DEFUNCT):
            continue
        yield node
        if node is not root and not node.has_state(SHOWING):
            continue
        for child in node.children():
            budget.check(visit=True)
            queue.append(child)


def ancestors(node, frame, budget):
    """Return NODE through FRAME; reject stale or unrelated focus objects."""
    result, seen = [], set()
    while node is not None:
        budget.check()
        if node.identity in seen or len(result) >= 64:
            raise CaptureError("Invalid accessibility parent chain")
        result.append(node)
        if node.identity == frame.identity:
            return result
        seen.add(node.identity)
        node = node.parent
    raise CaptureError("Accessibility focus no longer belongs to the active window")


def active_window(api, budget):
    """Find the single active accessible top-level window."""
    active = []
    for app in api.desktop().children():
        budget.check(visit=True)
        try:
            for frame in app.children():
                budget.check(visit=True)
                if not frame.has_state(DEFUNCT) and frame.has_state(ACTIVE):
                    active.append((app, frame))
        except AtspiError:
            # A closed or unresponsive background application is not a source.
            continue
    if len(active) != 1:
        raise CaptureError("No unambiguous active accessible window; check --list-apps, enable application accessibility, and retry from a KDE shortcut")
    return active[0]


def application_names(api, timeout=2.0):
    """List registered accessible applications without reading their content."""
    budget = Budget(timeout)
    names = set()
    for app in api.desktop().children():
        budget.check(visit=True)
        names.add(app.name)
        budget.check()
    return sorted(names)


def deepest_focus(paths):
    """Nested focused objects are one target; unrelated targets are ambiguous."""
    deepest = max(paths, key=len)
    chain = {node.identity for node in deepest}
    if any(path[0].identity not in chain for path in paths):
        raise CaptureError("Accessibility reports several unrelated focused objects")
    return deepest


def focus_path(frame, budget):
    """Prefer the collection query; bounded traversal covers older toolkits."""
    matches = frame.focused()
    if matches:
        paths = [ancestors(node, frame, budget) for node in matches]
        return deepest_focus(paths)
    # Some toolkits expose Collection only on the document, not the frame.
    for node in walk(frame, budget):
        budget.check()
        if node.identity != frame.identity and node.has_state(FOCUSED):
            matches = node.focused()
            paths = [ancestors(item, frame, budget) for item in matches] if matches else []
            return deepest_focus(paths) if paths else ancestors(node, frame, budget)
    return []


def source_document(frame, path, budget):
    """Prefer the focused document, otherwise one visible top-level document."""
    for node in path:
        budget.check()
        url = node.document_url()
        if url:
            return node, url
    documents = []
    queue, seen = deque([frame]), set()
    while queue:
        budget.check(visit=True)
        node = queue.popleft()
        if node.identity in seen:
            continue
        seen.add(node.identity)
        if node.has_state(DEFUNCT) or (node is not frame and not node.has_state(SHOWING)):
            continue
        url = node.document_url()
        if url is not None:
            if url:
                documents.append((node, url))
            continue  # Never search inside unrelated document content.
        for child in node.children():
            budget.check(visit=True)
            queue.append(child)
    if len(documents) > 1:
        raise CaptureError("Several visible documents expose URLs; focus the document to capture")
    return documents[0] if documents else (None, "")


def expand_text(node, text, start, budget, seen=None):
    """Expand selected hypertext placeholders without reading an entire page."""
    seen = set() if seen is None else seen
    if node.identity in seen or len(seen) >= 32:
        raise CaptureError("Cyclic or deeply nested accessible selection")
    seen = seen | {node.identity}
    if "\ufffc" not in text:
        return text
    parts = []
    for offset, char in enumerate(text, start):
        budget.check()
        if char != "\ufffc":
            parts.append(char)
            continue
        child = node.embedded(offset)
        if child is None or child.role == PASSWORD_TEXT:
            raise CaptureError("The selection contains an object with no readable text")
        ranges = child.selection_ranges()
        if ranges:
            parts.append("\n".join(expand_text(child, value, begin, budget, seen)
                                     for begin, _, value in ranges))
        else:
            value = child.text()
            if value is None:
                value = child.name
            parts.append(expand_text(child, value, 0, budget, seen))
    return "".join(parts)


def selection_text(path, budget, document=None):
    """Prefer the enclosing selection, stopping at a text field or document."""
    if any(node.role == PASSWORD_TEXT for node in path):
        return "unavailable", ""
    candidate, readable = None, False
    for node in path:
        budget.check()
        ranges = node.selection_ranges()
        if ranges is not None:
            readable = True
            if ranges:
                candidate = node, ranges
            # An empty input selection must not borrow the page's selection.
            if node.role == ENTRY or node.has_state(EDITABLE):
                break
        if document and node.identity == document.identity:
            break
    if candidate:
        node, ranges = candidate
        text = "\n".join(expand_text(node, value, start, budget)
                           for start, _, value in ranges)
        return ("selected", text) if text.strip() else ("none", "")
    return ("none" if readable else "unavailable"), ""


def snapshot(api, timeout=2.0, url_only=False):
    """Read one source snapshot before Emacs is asked to take focus."""
    budget = Budget(timeout)
    app, frame = active_window(api, budget)
    path = focus_path(frame, budget)
    document, url = source_document(frame, path, budget)
    try:
        parsed = urlsplit(url)
        valid_url = (not url or (parsed.scheme.lower() in ("http", "https", "file")
                     and (bool(parsed.netloc) or parsed.scheme.lower() == "file")
                     and not any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url)))
    except ValueError:
        valid_url = False
    if not valid_url:
        raise CaptureError("The application exposed an unsupported document URL (expected http, https, or file)")
    status, text = ("none", "") if url_only else selection_text(path, budget, document)
    if not url and status != "selected":
        raise CaptureError("The active application exposes neither a document URL nor selected text")
    result = {"version": 1, "application": app.name,
              "title": (document.name if document else "") or frame.name,
              "url": url, "text": text, "selection": status}
    budget.check()
    frame.refresh()
    if not frame.has_state(ACTIVE):
        raise CaptureError("The active window changed during capture; try again")
    confirmed_path = focus_path(frame, budget)
    if [node.identity for node in confirmed_path] != [node.identity for node in path]:
        raise CaptureError("The focused object changed during capture; try again")
    confirmed_document, confirmed_url = source_document(frame, confirmed_path, budget)
    if (confirmed_url != url or
            (confirmed_document.identity if confirmed_document else None) !=
            (document.identity if document else None)):
        raise CaptureError("The source document changed during capture; try again")
    if not url_only and selection_text(confirmed_path, budget, confirmed_document) != (status, text):
        raise CaptureError("The selection changed during capture; try again")
    budget.check()
    return result


def encode_snapshot(value):
    """Make a shell-free, bounded argument for the Emacs bridge."""
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(data) > MAX_PAYLOAD:
        raise CaptureError("Capture exceeds 64 KiB; select less text")
    return base64.b64encode(data).decode("ascii")


def send_to_emacs(value, client):
    """Wait for acknowledgement, not interactive Org template prompts."""
    encoded = encode_snapshot(value)
    expression = ("(condition-case err (progn (require 'org-wayland-link) "
                  f'(org-wayland-link-receive "{encoded}")) '
                  "(error (list 'org-wayland-link-error (error-message-string err))))")
    try:
        result = subprocess.run([client, "--alternate-editor=false", "--eval", expression],
                                capture_output=True, text=True, timeout=5)
    except subprocess.TimeoutExpired as error:
        raise CaptureError("Emacs did not acknowledge capture within five seconds") from error
    except OSError as error:
        raise CaptureError(f"Could not run emacsclient: {error}") from error
    if result.stderr.strip():
        print(result.stderr.strip(), file=sys.stderr)
    if result.returncode:
        raise CaptureError("Could not contact the Emacs server; start it with M-x server-start")
    if result.stdout.strip() != "(org-wayland-link-queued)":
        raise CaptureError(f"Emacs rejected capture: {result.stdout.strip()}")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    diagnostic = parser.add_mutually_exclusive_group()
    diagnostic.add_argument("--json", action="store_true", help="print the source snapshot without contacting Emacs")
    diagnostic.add_argument("--list-apps", action="store_true", help="list accessible application names as JSON, without reading content or contacting Emacs")
    parser.add_argument("--url-only", action="store_true", help="capture the document URL without selected text")
    parser.add_argument("--timeout", type=float, default=2.0, metavar="SECONDS", help="accessibility search budget (default: 2)")
    parser.add_argument("--emacsclient", default=os.environ.get("EMACSCLIENT", "emacsclient"), help="emacsclient executable")
    args = parser.parse_args(argv)
    try:
        if sys.platform != "linux":
            raise CaptureError("Capture requires a Linux desktop session with AT-SPI accessibility")
        if not 0 < args.timeout <= 30:
            raise CaptureError("--timeout must be greater than zero and at most 30 seconds")
        with Atspi() as api:
            if args.list_apps:
                print(json.dumps(application_names(api, args.timeout), ensure_ascii=False))
                return 0
            value = snapshot(api, args.timeout, args.url_only)
        encode_snapshot(value)  # Apply the same size limit in diagnostic mode.
        if args.json:
            print(json.dumps(value, ensure_ascii=False))
        else:
            if value["selection"] == "unavailable":
                print("org-wayland-link: Selected text is unavailable; capturing the source URL", file=sys.stderr)
            send_to_emacs(value, args.emacsclient)
        return 0
    except (CaptureError, AtspiError) as error:
        print(f"org-wayland-link: {error}", file=sys.stderr)
        # Optional desktop notification for a KDE shortcut with no terminal.
        notifier = shutil.which("notify-send")
        if notifier:
            try:
                subprocess.run([notifier, "org-wayland-link", str(error)],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=1)
            except (OSError, subprocess.TimeoutExpired):
                pass
        return 1


if __name__ == "__main__":
    sys.exit(main())
