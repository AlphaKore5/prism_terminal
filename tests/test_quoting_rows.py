"""Row numbers, dates and references are not quantities (PR #13), and what that must not break.

Real lines from the PR review (8-Dec-2026): half-inch pipe and M10 x 1.5 threads are everyday lines in a
manufacturer's RFQ and must not be taken for dates; a dimension written before the Qty column must not be
taken for the quantity.

Run from the engine root:  python -m pytest tests/test_quoting_rows.py
"""
import os
import sys
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core import quoting  # noqa: E402
from core.quoting import RateItem  # noqa: E402

ITEMS = [RateItem(code="SPR-C-0530", rate=Decimal(5)), RateItem(code="KJP-150", rate=Decimal(9)),
         RateItem(code="1128K", rate=Decimal(3))]


def _qty(line: str):
    """The (code, quantity) pairs read from one line against the rate list above."""
    return [(r.item.code, r.quantity) for r in quoting.find_requests(line, ITEMS)]


class RowQuantity(unittest.TestCase):
    def test_serial_number_is_not_the_quantity(self):
        self.assertEqual(_qty("1   SPR-C-0530   Compression spring   250 nos"), [("SPR-C-0530", Decimal(250))])
        self.assertEqual(_qty("2 KJP-150 chrome 600 pcs"), [("KJP-150", Decimal(600))])

    def test_serial_with_nothing_else_asks_a_person(self):
        self.assertEqual(_qty("1. KJP-150"), [("KJP-150", None)])

    def test_plain_quantities_are_unchanged(self):
        self.assertEqual(_qty("40 KJP-150"), [("KJP-150", Decimal(40))])
        self.assertEqual(_qty("1 KJP-150 x 250"), [("KJP-150", Decimal(250))])

    def test_a_dimension_before_the_qty_column_is_not_picked(self):
        # "2 m" is a length, "100 nos" the quantity; which is which is a person's call (auto-send can be on),
        # so the code is returned held, never with the 3 (serial) or the 2 (length).
        self.assertEqual(_qty("Sr 3  KJP-150   wire 2 m long   100 nos"), [("KJP-150", None)])

    def test_the_same_quantity_written_twice_is_not_ambiguous(self):
        self.assertEqual(_qty("1  KJP-150   100 nos (total 100 nos)"), [("KJP-150", Decimal(100))])


class SizesAreNotQuantities(unittest.TestCase):
    def test_the_count_wins_over_the_size(self):
        for line in ("200 nos L bracket 12 mm KJP-150", "200 nos L bracket 12mm KJP-150",
                     "200 nos of 12 mm KJP-150", "200 nos 3 inch KJP-150", "KJP-150 12 mm 200 nos",
                     "1 200 nos L bracket 12 mm KJP-150", "200 nos 32 OD KJP-150", "200 nos M10 KJP-150",
                     "50 x 40 mm KJP-150 - 200 nos", "need 200 nos, size 12 mm, KJP-150", "qty 200 : 12 mm KJP-150"):
            self.assertEqual(_qty(line), [("KJP-150", Decimal(200))], line)

    def test_a_size_and_no_clear_count_asks_a_person(self):
        for line in ("KJP-150 - 12 mm", "12 mm KJP-150", "200 nos 2.5 mtr KJP-150"):
            self.assertEqual(_qty(line), [("KJP-150", None)], line)

    def test_a_count_before_another_code_is_not_borrowed(self):
        self.assertEqual(_qty("200 nos KJP-150, 12 mm 1128K"), [("KJP-150", Decimal(200)), ("1128K", None)])

    def test_an_item_sold_by_the_foot_is_counted_in_feet(self):
        pipe = [RateItem(code="PIPE-1", rate=Decimal(5), unit="ft")]
        for line in ("PIPE-1 - 200 ft", "200 ft of PIPE-1"):
            self.assertEqual([r.quantity for r in quoting.find_requests(line, pipe)], [Decimal(200)], line)
        sold_in_pieces = [RateItem(code="PIPE-1", rate=Decimal(5))]        # 200 ft of a counted thing: a person is asked
        self.assertEqual([r.quantity for r in quoting.find_requests("PIPE-1 - 200 ft", sold_in_pieces)], [None])


class FreeTextLines(unittest.TestCase):
    def _read(self, text):
        return [(d, q) for d, q, _ in quoting.split_free_text_lines(text)]

    def test_fractions_and_decimals_in_a_description_are_kept(self):
        self.assertEqual(self._read("Pipe 1/2 - 100 nos"), [("Pipe 1/2", Decimal(100))])
        self.assertEqual(self._read("Bolt M10 x 1.5 - 200 nos"), [("Bolt M10 x 1.5", Decimal(200))])
        self.assertEqual(self._read("Rod 3.5 - 40 kg"), [("Rod 3.5", Decimal(40))])

    def test_a_size_is_not_a_quantity(self):
        self.assertEqual(self._read("L bracket - 12 mm - 200 nos"), [("L bracket - 12 mm", Decimal(200))])
        self.assertEqual(self._read("L bracket - 12 mm"), [])
        self.assertEqual(self._read("Plate - 50 x 40"), [])
        self.assertEqual(self._read("Washer - 1,200 nos"), [("Washer", Decimal(1200))])

    def test_dates_are_not_quantities(self):
        self.assertEqual(self._read("Send your quotation by 12-Dec-2026"), [])
        self.assertEqual(self._read("Send your quotation by 12-12-2026"), [])
        self.assertEqual(self._read("Reply by 12/12 - 2026"), [])

    def test_a_reference_number_is_not_a_quantity(self):
        self.assertEqual(self._read("Ref BP/RFQ/2026/311 - please quote"), [])

    def test_em_dash_separates_description_from_quantity(self):
        self.assertEqual(self._read("Gear box — 12 nos"), [("Gear box", Decimal(12))])

    def test_the_same_line_twice_is_one_line(self):
        self.assertEqual(self._read("Gear box - 12 nos\nGear box - 12 nos"), [("Gear box", Decimal(12))])


if __name__ == "__main__":
    unittest.main()
