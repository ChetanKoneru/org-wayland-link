"""Exercise the native boundary with ctypes-backed data, without a desktop."""

import ctypes as C
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import atspi


class BindingTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.api.atspi_init.return_value = 0
        self.api.atspi_get_desktop.return_value = 101
        self.api.atspi_accessible_get_text_iface.return_value = 101
        self.api.atspi_accessible_get_document_iface.return_value = 101
        self.api.atspi_accessible_get_collection_iface.return_value = 101
        self.owned = []
        self.factory = patch.object(atspi, "_API", return_value=self.api)
        self.factory.start()
        self.client = atspi.Atspi()
        self.node = self.client.desktop()

    def tearDown(self):
        self.client.close()
        self.factory.stop()

    def string(self, value):
        buffer = C.create_string_buffer(value.encode())
        self.owned.append(buffer)
        return C.addressof(buffer)

    def test_document_uri_and_firefox_docurl_fallback_free_results(self):
        self.api.atspi_document_get_document_attribute_value.side_effect = [self.string(""), self.string("https://firefox.test")]
        self.assertEqual("https://firefox.test", self.node.document_url())
        self.assertEqual([b"URI", b"DocURL"],
                         [call.args[1] for call in self.api.atspi_document_get_document_attribute_value.call_args_list])
        self.assertEqual(2, self.api.g_free.call_count)
        self.api.atspi_document_get_document_attribute_value.side_effect = [self.string("https://chromium.test")]
        self.assertEqual("https://chromium.test", self.node.document_url())

    def test_real_document_errors_are_not_treated_as_missing_attributes(self):
        self.api.atspi_document_get_document_attribute_value.side_effect = atspi.AtspiError("Connection closed")
        with self.assertRaisesRegex(atspi.AtspiError, "Connection closed"):
            self.node.document_url()
        self.assertEqual(1, self.api.atspi_document_get_document_attribute_value.call_count)
        self.api.g_object_unref.assert_called_with(101)

    def test_children_are_lazy_and_each_owned_reference_is_released_once(self):
        self.api.atspi_accessible_get_child_count.return_value = 100000
        self.api.atspi_accessible_get_child_at_index.return_value = 202
        children = self.node.children()
        self.assertEqual(0, self.api.atspi_accessible_get_child_at_index.call_count)
        child = next(children)
        self.assertEqual(202, child.identity)
        self.assertEqual(1, self.api.atspi_accessible_get_child_at_index.call_count)
        self.client.close()
        self.assertEqual([202, 101], [call.args[0] for call in self.api.g_object_unref.call_args_list])
        self.client.close()
        self.assertEqual(2, self.api.g_object_unref.call_count)
        with self.assertRaisesRegex(atspi.AtspiError, "closed"):
            child.text()

    def test_selection_struct_offsets_and_allocations(self):
        bounds = atspi._Range(2, 7)
        self.api.atspi_text_get_n_selections.return_value = 1
        self.api.atspi_text_get_selection.return_value = C.addressof(bounds)
        raw = self.string("héllo")
        self.api.atspi_text_get_text.return_value = raw
        self.assertEqual([(2, 7, "héllo")], self.node.selection_ranges())
        self.assertEqual((2, 7), self.api.atspi_text_get_text.call_args.args[1:3])
        self.assertEqual([raw, C.addressof(bounds)], [call.args[0] for call in self.api.g_free.call_args_list])

    def test_invalid_or_oversize_ranges_fail_before_reading_text(self):
        self.api.atspi_text_get_n_selections.return_value = 1
        for start, end in ((-1, 2), (2, 1), (0, 100000)):
            bounds = atspi._Range(start, end)
            self.api.atspi_text_get_selection.return_value = C.addressof(bounds)
            with self.assertRaises(atspi.AtspiError):
                self.node.selection_ranges()
        self.api.atspi_text_get_text.assert_not_called()
        self.api.atspi_text_get_character_count.return_value = 100000
        with self.assertRaises(atspi.AtspiError):
            self.node.text()
        self.api.atspi_text_get_text.assert_not_called()

    def test_native_gerror_is_reported_and_freed(self):
        error = atspi._GError(1, 7, b"Accessibility bus unavailable")
        def fail(_node, error_out):
            C.cast(error_out, C.POINTER(atspi._GERROR))[0] = C.pointer(error)
            return 0
        self.api.atspi_accessible_get_name.side_effect = fail
        with self.assertRaisesRegex(atspi.AtspiError, "bus unavailable"):
            _ = self.node.name
        self.api.g_error_free.assert_called_once()

    def test_collection_array_ownership_and_compact_unsupported_errors(self):
        pointers = (C.c_void_p * 2)(202, 303)
        array = atspi._GArray(C.cast(pointers, C.c_void_p), 2)
        self.api.atspi_collection_get_matches.return_value = C.addressof(array)
        self.assertEqual([202, 303], [node.identity for node in self.node.focused()])
        self.api.g_array_free.assert_called_once_with(C.addressof(array), 1)
        self.api.atspi_collection_get_matches.side_effect = atspi.AtspiError("org.freedesktop.DBus.Error.UnknownMethod")
        self.assertIsNone(self.node.focused())
        self.api.atspi_collection_get_matches.side_effect = atspi.AtspiError("Timed out")
        with self.assertRaisesRegex(atspi.AtspiError, "Timed out"):
            self.node.focused()


if __name__ == "__main__":
    unittest.main()
