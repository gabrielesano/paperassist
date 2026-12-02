"""Sorting controls and alphabetical ordering in the native References panel."""
import unittest
from unittest.mock import Mock

from support import QtTestCase, needs_qt


@needs_qt
class ReferencesSortTests(QtTestCase):
    use_client = False

    def _make_panel(self, refs):
        from paperassist.native.references_panel import ReferencesPanel

        panel = ReferencesPanel(Mock())
        self.addCleanup(panel.close)
        panel.refs = refs
        panel._fill()
        return panel

    def _labels(self, panel):
        return [panel._ref(panel.list.item(i).data(257))["id"] for i in range(panel.list.count())]

    def test_sort_combo_defaults_to_most_cited_and_supports_alphabetical_and_paper_order(self):
        refs = [
            {"id": "z", "label": "Zhang 2020", "authors": "Zhang", "year": "2020", "raw": "Zhang, A. 2020", "citation_count": 5},
            {"id": "m_old", "label": "Müller 1999", "authors": "Müller", "year": "1999", "raw": "Müller, D. 1999", "citation_count": 1},
            {"id": "a", "label": "1", "authors": "", "year": "2010", "raw": "1. Alpha, B. 2010, ApJ", "citation_count": 2},
            {"id": "m_new", "label": "Mostl 2012", "authors": "Möstl", "year": "2012", "raw": "Möstl, C. 2012", "citation_count": 9},
        ]
        panel = self._make_panel(refs)
        self.assertTrue(panel.sort_order.accessibleName())
        self.assertEqual(panel.sort_order.currentData(), "citations")
        self.assertEqual(self._labels(panel), ["m_new", "z", "a", "m_old"])

        panel.sort_order.setCurrentIndex(panel.sort_order.findData("alphabetical"))
        self.assertEqual(self._labels(panel), ["a", "m_new", "m_old", "z"])

        panel.sort_order.setCurrentIndex(panel.sort_order.findData("order"))
        self.assertEqual(self._labels(panel), ["z", "m_old", "a", "m_new"])

    def test_switching_sort_order_preserves_filter_and_expanded_card(self):
        refs = [
            {"id": "b", "label": "Beta 2021", "authors": "Beta", "year": "2021", "raw": "Beta, B. 2021 solar", "citation_count": 4},
            {"id": "a", "label": "Alpha 2019", "authors": "Alpha", "year": "2019", "raw": "Alpha, A. 2019 solar", "citation_count": 1},
            {"id": "other", "label": "Gamma 2018", "authors": "Gamma", "year": "2018", "raw": "Gamma, G. 2018 stellar", "citation_count": 10},
        ]
        panel = self._make_panel(refs)
        panel.filter.setText("solar")
        self.assertEqual(self._labels(panel), ["b", "a"])

        panel._expand(panel._item("a"))
        self.assertEqual(panel.expanded, "a")

        panel.sort_order.setCurrentIndex(panel.sort_order.findData("alphabetical"))
        self.assertEqual(self._labels(panel), ["a", "b"])
        self.assertEqual(panel.expanded, "a")
        self.assertIsNotNone(panel.list.itemWidget(panel._item("a")))
