"""New purchases nobody has ordered yet, on the register (9-Dec-2026).

The register was built from PO lines, so a new purchase was invisible until
purchasing ordered it. That is 729 lines on the 2-Dec-2026 export, and five of
them were raised after the verdict cutover, captured, judged, and shown to
nobody.

The database half -- which requisitions are open -- is the repair rule less its
reservation condition, and both of its remaining predicates already have tests
(``test_i8_rules.py``). What is new and worth pinning here is what a request
row then SAYS it is, because every row served before this was a repair by
construction and the code said so in two places.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest

from app.api.i8 import mappers
from app.initiatives.i8.config import I8Settings
from app.initiatives.i8.register import NEW_PURCHASE, REPAIR
from app.initiatives.i8.requisitions import RepairRequest


def request_for(document_type: str, **overrides) -> RepairRequest:
    fields = dict(
        purchase_requisition="1000327379",
        item="10",
        material_id="8000004252",
        plant="1500",
        description="Motor",
        quantity=Decimal(2),
        unit="EA",
        requested_on=date(2026, 12, 1),
        need_date=None,
        department="10305",
        requisition_status="B",
        document_type=document_type,
        repair_order=None,
        reservation=None,
        days_open=8,
        aging_bucket="0-30",
    )
    fields.update(overrides)
    return RepairRequest(**fields)


def chain(request: RepairRequest):
    return mappers.request_chain(
        request, I8Settings(_env_file=None, unified_register_enabled=True)
    )


class TestARequestRowSaysWhichHalfItIs:
    """Until today every PR row was a repair, so the mapper hard-coded it.
    Both halves are served now and the row has to be read, not assumed."""

    def test_a_repair_requisition_still_reads_as_a_repair(self) -> None:
        assert chain(request_for("ZMNP")).line_type == REPAIR

    def test_a_normal_purchase_requisition_reads_as_a_new_purchase(self) -> None:
        assert chain(request_for("NB")).line_type == NEW_PURCHASE

    def test_the_other_purchase_type_does_too(self) -> None:
        assert chain(request_for("ZMPR")).line_type == NEW_PURCHASE

    def test_a_requisition_with_no_document_type_is_not_called_a_repair(self) -> None:
        """Only ZMNP is a repair. Anything else on an 80-series part is a new
        purchase, including nothing at all -- the same reading the PO half
        uses."""
        assert chain(request_for(None)).line_type == NEW_PURCHASE

    def test_the_sap_document_type_travels_for_the_export(self) -> None:
        assert chain(request_for("NB")).sap_doc_type == "NB"


class TestTheHalfIsDecidedTheSameWayEverywhere:
    """The mapper decides what a row shows and the register's lineType filter
    decides whether it is shown. If those two ever disagree, a row appears
    under a filter that then renders it as the other half."""

    @pytest.mark.parametrize(
        "document_type,expected",
        [("ZMNP", REPAIR), ("NB", NEW_PURCHASE), ("ZMPR", NEW_PURCHASE), (None, NEW_PURCHASE)],
    )
    def test_the_filter_and_the_row_agree(self, document_type, expected) -> None:
        cfg = I8Settings(_env_file=None, unified_register_enabled=True)
        request = request_for(document_type)

        # The filter's test, as app/api/i8/router.py applies it.
        filtered = (
            REPAIR
            if getattr(request, "document_type", None) == cfg.repair_pr_doc_type
            else NEW_PURCHASE
        )
        assert filtered == expected
        assert chain(request).line_type == filtered


class TestTheSwitchStillGovernsIt:
    def test_new_purchase_requests_default_to_none_on_a_snapshot(self) -> None:
        """A snapshot built before this field existed, and every test double,
        simply has none -- the register reads it with getattr."""
        from app.initiatives.i8.service import Snapshot

        assert Snapshot.__dataclass_fields__["new_purchase_requests"].default == ()

    def test_the_codec_version_moved(self) -> None:
        """The snapshot gained a field. A stored payload from before it holds
        no new purchases at all, so it has to be rejected rather than served
        as an empty list."""
        from app.initiatives.i8.snapshot_store.codec import CODEC_VERSION

        assert CODEC_VERSION >= 14
