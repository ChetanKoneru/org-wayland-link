"""Small ctypes binding for the read-only AT-SPI calls used by capture.

This intentionally exposes only the traversal, text, document, and hypertext
calls needed by the launcher.  It is not a general AT-SPI binding.
"""

# ABI/ownership source: https://gitlab.gnome.org/GNOME/at-spi2-core
# Headers used: atspi-accessible.h, atspi-text.h, atspi-document.h,
# atspi-hypertext.h, atspi-collection.h, and atspi-matchrule.h.

from __future__ import annotations

import ctypes as C
from typing import Optional


# Values in AtspiStateType / AtspiRole, from atspi-constants.h.
STATE_ACTIVE = 1
STATE_DEFUNCT = 6
STATE_FOCUSED = 12
STATE_SHOWING = 25
ROLE_PASSWORD_TEXT = 40
MAX_TEXT_CHARS = 65_536
MAX_SELECTIONS = 64


class AtspiError(RuntimeError):
    """An AT-SPI/GLib error returned by a fallible call."""


def _unknown_attribute(error: AtspiError) -> bool:
    message = str(error).lower()
    return "unknown" in message and ("attribute" in message or "property" in message)


def _collection_unsupported(error: AtspiError) -> bool:
    message = str(error).lower()
    return any(word in message for word in (
        "not implemented", "not supported", "unknown method", "unknownmethod",
        "unknown interface", "unknowninterface", "no such method"))


class _GError(C.Structure):
    _fields_ = [("domain", C.c_uint), ("code", C.c_int), ("message", C.c_char_p)]


_P = C.c_void_p
_GERROR = C.POINTER(_GError)


class _API:
    """Typed symbols.  Pointer results are deliberately c_void_p, not c_char_p."""

    def __init__(self) -> None:
        try:
            # Stable Linux SONAMEs; avoid find_library's subprocess lookup.
            self.atspi = C.CDLL("libatspi.so.0")
            self.glib = C.CDLL("libglib-2.0.so.0")
            self.gobject = C.CDLL("libgobject-2.0.so.0")
        except OSError as exc:
            raise AtspiError("could not load AT-SPI libraries: " + str(exc)) from exc
        self._bind()

    def _f(self, lib, name, restype, *argtypes) -> None:
        fn = getattr(lib, name)
        fn.restype, fn.argtypes = restype, list(argtypes)
        setattr(self, name, fn)

    def _bind(self) -> None:
        a, g, o = self.atspi, self.glib, self.gobject
        self._f(a, "atspi_init", C.c_int)
        self._f(a, "atspi_exit", C.c_int)
        self._f(a, "atspi_set_timeout", None, C.c_int, C.c_int)
        self._f(a, "atspi_get_desktop", _P, C.c_int)
        self._f(a, "atspi_accessible_get_child_count", C.c_int, _P, C.POINTER(_GERROR))
        self._f(a, "atspi_accessible_get_child_at_index", _P, _P, C.c_int, C.POINTER(_GERROR))
        self._f(a, "atspi_accessible_get_parent", _P, _P, C.POINTER(_GERROR))
        self._f(a, "atspi_accessible_get_name", _P, _P, C.POINTER(_GERROR))
        self._f(a, "atspi_accessible_get_role", C.c_int, _P, C.POINTER(_GERROR))
        self._f(a, "atspi_accessible_get_state_set", _P, _P)
        self._f(a, "atspi_accessible_get_text_iface", _P, _P)
        self._f(a, "atspi_accessible_get_document_iface", _P, _P)
        self._f(a, "atspi_accessible_get_hypertext_iface", _P, _P)
        self._f(a, "atspi_accessible_get_collection_iface", _P, _P)
        self._f(a, "atspi_accessible_clear_cache", None, _P)
        self._f(a, "atspi_state_set_contains", C.c_int, _P, C.c_int)
        self._f(a, "atspi_state_set_new", _P, _P)
        self._f(a, "atspi_state_set_add", None, _P, C.c_int)
        self._f(a, "atspi_match_rule_new", _P, _P, C.c_int, _P, C.c_int, _P, C.c_int, _P, C.c_int, C.c_int)
        self._f(a, "atspi_collection_get_matches", _P, _P, _P, C.c_int, C.c_int, C.c_int, C.POINTER(_GERROR))
        self._f(a, "atspi_text_get_text", _P, _P, C.c_int, C.c_int, C.POINTER(_GERROR))
        self._f(a, "atspi_text_get_character_count", C.c_int, _P, C.POINTER(_GERROR))
        self._f(a, "atspi_text_get_n_selections", C.c_int, _P, C.POINTER(_GERROR))
        self._f(a, "atspi_text_get_selection", _P, _P, C.c_int, C.POINTER(_GERROR))
        self._f(a, "atspi_document_get_document_attribute_value", _P, _P, C.c_char_p, C.POINTER(_GERROR))
        self._f(a, "atspi_hypertext_get_link_index", C.c_int, _P, C.c_int, C.POINTER(_GERROR))
        self._f(a, "atspi_hypertext_get_link", _P, _P, C.c_int, C.POINTER(_GERROR))
        self._f(a, "atspi_hyperlink_get_object", _P, _P, C.c_int, C.POINTER(_GERROR))
        self._f(g, "g_free", None, _P)
        self._f(g, "g_array_free", _P, _P, C.c_int)
        self._f(g, "g_error_free", None, _GERROR)
        self._f(o, "g_object_unref", None, _P)


class _Range(C.Structure):
    _fields_ = [("start_offset", C.c_int), ("end_offset", C.c_int)]


class _GArray(C.Structure):
    _fields_ = [("data", _P), ("len", C.c_uint)]


class Atspi:
    """A short-lived AT-SPI client.  All Node references die with this context."""

    def __init__(self, timeout_ms: int = 300) -> None:
        if timeout_ms < -1:
            raise ValueError("timeout_ms must be -1 or non-negative")
        self._api = _API()
        self._nodes: list[Node] = []
        self._closed = False
        # This is process-global in libatspi; set it before the first call.
        self._api.atspi_set_timeout(timeout_ms, timeout_ms)
        result = self._api.atspi_init()
        if result not in (0, 1):
            self._api.atspi_exit()
            self._closed = True
            raise AtspiError("atspi_init failed (status %d)" % result)

    def __enter__(self) -> "Atspi":
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _check_open(self) -> None:
        if self._closed:
            raise AtspiError("AT-SPI context is closed")

    def _node(self, pointer: _P) -> "Node":
        self._check_open()
        if not pointer:
            raise AtspiError("AT-SPI unexpectedly returned a null accessible")
        node = Node(self, int(pointer))
        self._nodes.append(node)
        return node

    def _call(self, fn, *args):
        error = _GERROR()
        value = fn(*args, C.byref(error))
        if error:
            try:
                message = error.contents.message or b"AT-SPI error"
                raise AtspiError(message.decode("utf-8", "replace"))
            finally:
                self._api.g_error_free(error)
        return value

    def _string(self, pointer: _P) -> str:
        # AT-SPI returns newly allocated UTF-8 gchar* strings.
        if not pointer:
            return ""
        try:
            return C.string_at(pointer).decode("utf-8", "replace")
        finally:
            self._api.g_free(pointer)

    def desktop(self) -> "Node":
        return self._node(self._api.atspi_get_desktop(0))

    def focused(self) -> Optional[list["Node"]]:
        """Return up to 16 focused accessibles, or None without Collection."""
        return self.desktop().focused()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        # Every accessible and every *_iface getter is transfer-full.
        for node in reversed(self._nodes):
            if node._pointer:
                self._api.g_object_unref(node._pointer)
                node._pointer = 0
        self._nodes.clear()
        self._api.atspi_exit()


class Node:
    """A transfer-full ``AtspiAccessible*`` owned by its Atspi context."""

    __slots__ = ("_atspi", "_pointer", "_identity")

    def __init__(self, atspi: Atspi, pointer: int) -> None:
        self._atspi, self._pointer, self._identity = atspi, pointer, pointer

    def _p(self) -> _P:
        self._atspi._check_open()
        if not self._pointer:
            raise AtspiError("AT-SPI node is released")
        return _P(self._pointer)

    @property
    def identity(self) -> int:
        return self._identity

    @property
    def name(self) -> str:
        return self._atspi._string(self._atspi._call(self._atspi._api.atspi_accessible_get_name, self._p()))

    @property
    def role(self) -> int:
        return int(self._atspi._call(self._atspi._api.atspi_accessible_get_role, self._p()))

    @property
    def parent(self) -> Optional["Node"]:
        pointer = self._atspi._call(self._atspi._api.atspi_accessible_get_parent, self._p())
        return self._atspi._node(pointer) if pointer else None

    def children(self):
        """Yield child nodes lazily; callers must bound their traversal."""
        count = int(self._atspi._call(self._atspi._api.atspi_accessible_get_child_count, self._p()))
        if count < 0:
            raise AtspiError("AT-SPI returned an invalid child count")
        for index in range(count):
            pointer = self._atspi._call(self._atspi._api.atspi_accessible_get_child_at_index, self._p(), index)
            if pointer:
                yield self._atspi._node(pointer)

    def has_state(self, state: int) -> bool:
        states = self._atspi._api.atspi_accessible_get_state_set(self._p())
        if not states:
            raise AtspiError("AT-SPI returned no state set")
        try:
            return bool(self._atspi._api.atspi_state_set_contains(states, int(state)))
        finally:
            self._atspi._api.g_object_unref(states)

    def _iface(self, getter) -> _P:
        # Interface getters return a transfer-full ref to the same GObject.
        return getter(self._p())

    def text(self, start: int = 0, end: int = -1) -> Optional[str]:
        iface = self._iface(self._atspi._api.atspi_accessible_get_text_iface)
        if not iface:
            return None
        try:
            start, end = int(start), int(end)
            if start < 0:
                raise ValueError("start must be non-negative")
            if end == -1:
                end = int(self._atspi._call(self._atspi._api.atspi_text_get_character_count, iface))
            if end < start or end - start > MAX_TEXT_CHARS:
                raise AtspiError("requested AT-SPI text range exceeds %d characters" % MAX_TEXT_CHARS)
            return self._atspi._string(self._atspi._call(self._atspi._api.atspi_text_get_text, iface, start, end))
        finally:
            self._atspi._api.g_object_unref(iface)

    def selection_ranges(self) -> Optional[list[tuple[int, int, str]]]:
        iface = self._iface(self._atspi._api.atspi_accessible_get_text_iface)
        if not iface:
            return None
        try:
            count = int(self._atspi._call(self._atspi._api.atspi_text_get_n_selections, iface))
            if count < 0 or count > MAX_SELECTIONS:
                raise AtspiError("AT-SPI returned an invalid selection count")
            result = []
            for index in range(count):
                raw = self._atspi._call(self._atspi._api.atspi_text_get_selection, iface, index)
                if not raw:
                    raise AtspiError("AT-SPI returned no selection range")
                try:
                    bounds = C.cast(raw, C.POINTER(_Range)).contents
                    if (bounds.start_offset < 0 or bounds.end_offset < bounds.start_offset
                            or bounds.end_offset - bounds.start_offset > MAX_TEXT_CHARS):
                        raise AtspiError("AT-SPI returned an invalid or oversized selection range")
                    text = self._atspi._string(self._atspi._call(
                        self._atspi._api.atspi_text_get_text, iface,
                        bounds.start_offset, bounds.end_offset))
                    result.append((bounds.start_offset, bounds.end_offset, text))
                finally:
                    self._atspi._api.g_free(raw)
            return result
        finally:
            self._atspi._api.g_object_unref(iface)

    def document_url(self) -> Optional[str]:
        iface = self._iface(self._atspi._api.atspi_accessible_get_document_iface)
        if not iface:
            return None
        try:
            # Chromium exposes URI; Firefox exposes DocURL.  A missing
            # attribute can be either an empty value or an unknown-attribute
            # error, but other errors are real failures.
            for attribute in (b"URI", b"DocURL"):
                try:
                    value = self._atspi._string(self._atspi._call(
                        self._atspi._api.atspi_document_get_document_attribute_value,
                        iface, attribute))
                except AtspiError as exc:
                    if not _unknown_attribute(exc):
                        raise
                    value = ""
                if value:
                    return value
            return ""
        finally:
            self._atspi._api.g_object_unref(iface)

    def focused(self) -> Optional[list["Node"]]:
        """Return up to 16 focused descendants via Collection.GetMatches.

        ``None`` only means this accessible lacks Collection or its provider
        explicitly says the Collection method is unsupported.  Other errors
        are retained rather than being converted to a false no-focus result.
        """
        collection = self._iface(self._atspi._api.atspi_accessible_get_collection_iface)
        if not collection:
            return None
        states = rule = matches = _P()
        try:
            states = self._atspi._api.atspi_state_set_new(None)
            if not states:
                raise AtspiError("could not create AT-SPI state set")
            self._atspi._api.atspi_state_set_add(states, STATE_FOCUSED)
            # CollectionMatchType.ALL and CollectionSortOrder.CANONICAL are 1.
            rule = self._atspi._api.atspi_match_rule_new(states, 1, None, 1, None, 1, None, 1, 0)
            if not rule:
                raise AtspiError("could not create AT-SPI match rule")
            try:
                matches = self._atspi._call(
                    self._atspi._api.atspi_collection_get_matches,
                    collection, rule, 1, 16, 1)
            except AtspiError as exc:
                if _collection_unsupported(exc):
                    return None
                raise
            if not matches:
                raise AtspiError("AT-SPI Collection.GetMatches returned no array")
            array = C.cast(matches, C.POINTER(_GArray)).contents
            pointers = C.cast(array.data, C.POINTER(_P)) if array.len else None
            nodes = [self._atspi._node(pointers[index]) for index in range(array.len)]
            if len(nodes) >= 16:
                raise AtspiError("AT-SPI focused-result cap reached; focus is ambiguous")
            return nodes
        finally:
            if matches:
                self._atspi._api.g_array_free(matches, 1)
            if rule:
                self._atspi._api.g_object_unref(rule)
            if states:
                self._atspi._api.g_object_unref(states)
            self._atspi._api.g_object_unref(collection)

    def embedded(self, offset: int) -> Optional["Node"]:
        iface = self._iface(self._atspi._api.atspi_accessible_get_hypertext_iface)
        if not iface:
            return None
        try:
            index = int(self._atspi._call(self._atspi._api.atspi_hypertext_get_link_index, iface, int(offset)))
            if index < 0:
                return None
            link = self._atspi._call(self._atspi._api.atspi_hypertext_get_link, iface, index)
            if not link:
                return None
            try:
                child = self._atspi._call(self._atspi._api.atspi_hyperlink_get_object, link, 0)
                return self._atspi._node(child) if child else None
            finally:
                self._atspi._api.g_object_unref(link)
        finally:
            self._atspi._api.g_object_unref(iface)

    def refresh(self) -> None:
        self._atspi._api.atspi_accessible_clear_cache(self._p())
