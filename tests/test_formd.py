from __future__ import annotations

from pathlib import Path

from region_atlas import metrics
from region_atlas.ingest.common import Classifier, load_hubs
from region_atlas.ingest.formd import apply_primary_doc, parse_primary_doc
from region_atlas.store import connect, init_workspace, insert_rows

DOC = b"""<?xml version="1.0"?>
<edgarSubmission>
  <primaryIssuer><entityName>Helix Bio Inc</entityName>
    <issuerAddress><city>Cambridge</city><stateOrCountry>MA</stateOrCountry><zipCode>02139</zipCode></issuerAddress>
  </primaryIssuer>
  <relatedPersonsList>
    <relatedPersonInfo>
      <relatedPersonName><firstName>Ann</firstName><lastName>Lee</lastName></relatedPersonName>
      <relatedPersonAddress><city>Cambridge</city><stateOrCountry>MA</stateOrCountry><zipCode>02139</zipCode></relatedPersonAddress>
      <relatedPersonRelationshipList><relationship>Executive Officer</relationship><relationship>Director</relationship></relatedPersonRelationshipList>
    </relatedPersonInfo>
    <relatedPersonInfo>
      <relatedPersonName><firstName>Bo</firstName><lastName>Chen</lastName></relatedPersonName>
      <relatedPersonAddress><city>Menlo Park</city><stateOrCountry>CA</stateOrCountry><zipCode>94025</zipCode></relatedPersonAddress>
      <relatedPersonRelationshipList><relationship>Director</relationship></relatedPersonRelationshipList>
    </relatedPersonInfo>
  </relatedPersonsList>
  <offeringData>
    <industryGroup><industryGroupType>Biotechnology</industryGroupType></industryGroup>
    <typeOfFiling><dateOfFirstSale><value>2026-10-20</value></dateOfFirstSale></typeOfFiling>
    <offeringSalesAmounts><totalAmountSold>42000000</totalAmountSold></offeringSalesAmounts>
  </offeringData>
</edgarSubmission>"""


def test_form_d_round_becomes_a_capital_flow(tmp_path: Path) -> None:
    doc = parse_primary_doc(DOC)
    assert (doc.issuer, doc.industry, doc.amount_sold, doc.is_company) == (
        "Helix Bio Inc",
        "Biotechnology",
        42e6,
        True,
    )
    init_workspace(tmp_path)
    with connect(tmp_path) as con:
        eid = "evt:sec:0001-26-000001"
        insert_rows(
            con,
            "event",
            [
                {
                    "event_id": eid,
                    "event_type": "round.closed",
                    "occurred_at": "2026-11-03",
                    "time_precision": "day",
                    "derivation": "source",
                    "source": "sec-form-d",
                    "producer": "t",
                    "attrs": {"enriched": False},
                }
            ],
        )
        insert_rows(
            con,
            "event_place",
            [
                {
                    "event_id": eid,
                    "place_id": "place:csa:148",
                    "role": "destination",
                    "weight": 1.0,
                    "basis": "hq",
                }
            ],
        )
        apply_primary_doc(con, eid, doc, load_hubs(con), Classifier.load(con))
        metrics.build(con)
        flow = metrics.query(con, metric_id="capital_flow", counting="whole", topics=["topic:bio"])
        # Hub ends, and the same flow rolled up to their states; never US to US.
        assert [(r["scope_id"], r["direction"], r["value"]) for r in flow] == [
            ("corridor:place:csa:148~place:csa:488", "place:csa:488>place:csa:148", 1.0),
            ("corridor:place:iso:US-CA~place:iso:US-MA", "place:iso:US-CA>place:iso:US-MA", 1.0),
        ]
        raised = metrics.query(
            con, metric_id="round_usd", scopes=["place:csa:148"], topics=["topic:*"]
        )
        assert raised[0]["value"] == 42e6


def test_rerun_over_a_wider_window_clears_gaps_inside_it(tmp_path: Path) -> None:
    from datetime import date

    from region_atlas.ingest.common import clear_gaps, record_gap

    init_workspace(tmp_path)
    with connect(tmp_path) as con:
        record_gap(con, "sec-form-d", date(2026, 10, 20), date(2026, 11, 10), "x", "p")
        record_gap(con, "sec-form-d", date(2026, 9, 1), date(2026, 10, 5), "older", "p")
        record_gap(con, "sec-form-d", date(2026, 10, 20), date(2026, 11, 10), "y", "other")
        clear_gaps(con, "sec-form-d", date(2026, 10, 1), date(2026, 11, 10), "p")
        left = con.execute("SELECT reason FROM source_gap ORDER BY reason").fetchall()
    assert left == [("older",), ("y",)]


def test_financial_vehicle_counts_as_a_fund_without_origin(tmp_path: Path) -> None:
    vehicle = DOC.replace(b"<entityName>", b"<entityType>Other</entityType><entityName>").replace(
        b"Biotechnology", b"Other"
    )
    doc = parse_primary_doc(vehicle)
    assert not doc.is_company
    init_workspace(tmp_path)
    with connect(tmp_path) as con:
        eid = "evt:sec:0001-26-000002"
        insert_rows(
            con,
            "event",
            [
                {
                    "event_id": eid,
                    "event_type": "round.closed",
                    "occurred_at": "2026-11-03",
                    "time_precision": "day",
                    "derivation": "source",
                    "source": "sec-form-d",
                    "producer": "t",
                    "attrs": {"enriched": False},
                }
            ],
        )
        insert_rows(
            con,
            "event_place",
            [{"event_id": eid, "place_id": "place:csa:148", "role": "destination", "basis": "hq"}],
        )
        apply_primary_doc(con, eid, doc, load_hubs(con), Classifier.load(con))
        assert con.execute("SELECT event_type FROM event").fetchall() == [("fund.closed",)]
        assert con.execute("SELECT role FROM event_place").fetchall() == [("subject",)]
        metrics.build(con)
        assert metrics.query(con, metric_id="round_usd") == []
        funds = metrics.query(con, metric_id="fund_usd", scopes=["place:csa:148"])
        assert funds[0]["value"] == 42e6
