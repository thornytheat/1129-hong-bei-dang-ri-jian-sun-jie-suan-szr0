import pytest

from bakerylot import delivery
from bakerylot.donation_pledge.analysis import note_id, plan
from bakerylot.donation_pledge.contracts import Handover, RecordError
from bakerylot.donation_pledge.service import PledgeBook, inspect, preview


@pytest.fixture
def document():
    return {'movement': 'MOVEMENT', 'note': 'NOTE', 'lot': 'LOT', 'units': 0, 'day': 1, 'posted_min': 0}


def test_contract_round_trip(document):
    entry = Handover.parse(document)
    assert entry.evidence() == document
    assert Handover.parse(entry.evidence()) == entry


def test_record_identity_normalizes_fullwidth(document):
    document['movement'] = "　ＡＢＣ-１２　"
    entry = Handover.parse(document)
    assert getattr(entry, 'movement') == "ABC-12"


def test_missing_identity_isolated(document):
    missing = dict(document)
    del missing['movement']
    intake = inspect([missing, document])
    assert intake.read_count == 2
    assert intake.accepted_count == 1
    assert intake.rejection_counts() == {"TEXT_REQUIRED": 1}
    assert intake.rejected[0].row == 1
    assert intake.rejected[0].field == 'movement'


def test_boolean_is_not_magnitude(document):
    document['units'] = True
    with pytest.raises(RecordError, match="NUMBER_REQUIRED"):
        Handover.parse(document)


def test_nonfinite_measure_isolated(document):
    corrupted = {**document, 'units': "nan"}
    batch = inspect([document, corrupted, document])
    assert [item.evidence() for item in batch.records] == [document, document]
    assert batch.rejected[0].row == 2
    assert batch.evidence()["reason_counts"]["NUMBER_NONFINITE"] == 1


def test_invalid_range_reserves_no_entry(document):
    document['units'] = 0 - 1
    intake = inspect([document])
    assert intake.accepted_count == 0
    assert intake.rejected[0].field == 'units'
    assert intake.rejected[0].reason == "NUMBER_RANGE"


def candidate(lot, **changes):
    base = {"lot": lot, "station": "北厅", "sku": "蜂蜜燕麦", "available": 20, "sale_high": 14,
            "markdown_held": 0, "pledged_hold": 0, "expiry": 1300, "calibrated": True,
            "in_support": True, "variance": False}
    base.update(changes)
    return base


def test_calibrated_upper_bound_stays_full_price():
    # 留够校准后销量上界所需的正价货，只承诺上界之外的件数。
    lines, exclusions = plan([candidate("L-1", available=20, sale_high=14, markdown_held=2)], pickup_min=1260)
    assert not exclusions
    assert lines[0]["pledged"] == 4
    assert lines[0]["sale_high"] == 14
    assert lines[0]["outstanding"] == 4 and lines[0]["handed"] == 0


def test_uncalibrated_lot_is_not_committed():
    # 缺校准样本的炉次暂不承诺。
    lines, exclusions = plan([candidate("L-1", calibrated=False)], pickup_min=1260)
    assert not lines
    assert exclusions[0]["reason"] == "缺校准样本"


def test_shifted_lot_is_not_committed():
    lines, exclusions = plan([candidate("L-1", in_support=False)], pickup_min=1260)
    assert not lines
    assert exclusions[0]["reason"] == "超出历史工况"


def test_variance_lot_is_not_committed():
    lines, exclusions = plan([candidate("L-1", variance=True)], pickup_min=1260)
    assert not lines
    assert exclusions[0]["reason"] == "盘亏待核对"


def test_pickup_at_expiry_excludes_lot():
    # TRAP-63 取货时已到下架时间的炉次不入单（半开营业区间）。
    lines, exclusions = plan([candidate("L-1", expiry=1260)], pickup_min=1260)
    assert not lines
    assert exclusions[0]["reason"] == "取货时已下架"
    lines, _ = plan([candidate("L-1", expiry=1260)], pickup_min=1259)
    assert lines and lines[0]["pledged"] == 6


def test_markdown_and_pledge_never_share_inventory():
    # TRAP-61 同一份库存不能两头占：折价核准照旧，承诺只取余量。
    lines, exclusions = plan([candidate("L-1", available=20, sale_high=14, markdown_held=6)], pickup_min=1260)
    assert not lines
    assert exclusions[0]["reason"] == "折价核准占用"
    lines, _ = plan([candidate("L-1", available=20, sale_high=14, markdown_held=4)], pickup_min=1260)
    assert lines[0]["pledged"] == 2
    assert lines[0]["pledged"] + 4 <= 20 - 14


def test_issued_hold_keeps_pool_exclusive():
    lines, exclusions = plan([candidate("L-1", pledged_hold=6)], pickup_min=1260)
    assert not lines
    assert exclusions[0]["reason"] == "折价核准占用"


def test_zero_pool_lot_reports_full_price_state():
    lines, exclusions = plan([candidate("L-1", available=14, sale_high=14)], pickup_min=1260)
    assert not lines
    assert exclusions[0]["reason"] == "正价可售完"


def test_note_id_is_content_determined():
    lines, _ = plan([candidate("B-2"), candidate("A-1")], pickup_min=1260)
    assert note_id(28, 1260, lines) == note_id(28, 1260, list(reversed(lines)))
    assert note_id(28, 1260, lines) != note_id(28, 1261, lines)
    assert note_id(29, 1260, lines) != note_id(28, 1260, lines)


def test_reissue_returns_existing_note():
    # 重试不重复出单，已生效的一方照旧。
    book = PledgeBook()
    note, created = book.issue(preview([candidate("L-1")], day=28, pickup_min=1260, capacity_yuan=80))
    assert created and note["status"] == "已出单"
    again, created = book.issue(preview([candidate("L-1", available=9)], day=28, pickup_min=1260, capacity_yuan=99))
    assert not created
    assert again == note
    assert book.holds(28) == {"L-1": 6}
    assert book.holds(29) == {}


def test_interrupted_confirm_retry_counts_handover_once():
    # TRAP-62 捐赠已过账但确认中断：重试不重复出单，已交接件数只扣一次。
    book = PledgeBook()
    note, _ = book.issue(preview([candidate("L-1"), candidate("L-2", available=10, sale_high=4)],
                                 day=28, pickup_min=1260, capacity_yuan=80))
    confirmed = book.confirm(note["note"], posted_min=1260)
    assert confirmed["status"] == "已确认"
    assert confirmed["handed_total"] == confirmed["total"] == 12
    assert all(line["handed"] == line["pledged"] and line["outstanding"] == 0
               for line in confirmed["lines"])
    version = book.version
    retry = book.confirm(note["note"], posted_min=1260)
    assert retry == confirmed
    assert book.version == version
    assert sum(line["handed"] for line in retry["lines"]) == 12


def test_confirm_unknown_note_returns_none():
    assert PledgeBook().confirm("DN-000000000000", posted_min=1260) is None


@pytest.fixture(autouse=True)
def clean_book():
    delivery.donation_book().clear()
    yield
    delivery.donation_book().clear()


def test_overview_shows_pending_note_with_pickup_rule():
    client = delivery.application.test_client()
    donation = client.get("/api/overview").get_json()["donation"]
    assert donation["status"] == "待出单"
    assert donation["note"].startswith("DN-")
    by_lot = {line["lot"]: line for line in donation["lines"]}
    assert by_lot["炉-28-03"]["pledged"] == 8
    excluded = {item["lot"]: item["reason"] for item in donation["exclusions"]}
    assert excluded["炉-28-09"] == "取货时已下架"
    assert excluded["炉-28-06"] == "盘亏待核对"


def test_pledge_endpoint_issues_once_and_retries_safely():
    client = delivery.application.test_client()
    first = client.post("/api/donations/pledge", json={})
    assert first.status_code == 201
    note = first.get_json()["donation"]
    assert note["status"] == "已出单" and note["total"] > 0
    retry = client.post("/api/donations/pledge", json={})
    assert retry.status_code == 200
    assert retry.get_json()["donation"] == note


def test_confirm_retry_deducts_handover_once():
    client = delivery.application.test_client()
    note = client.post("/api/donations/pledge", json={}).get_json()["donation"]
    confirmed = client.post("/api/donations/confirm", json={"note": note["note"]})
    assert confirmed.status_code == 200
    done = confirmed.get_json()["donation"]
    assert done["status"] == "已确认"
    assert done["handed_total"] == done["total"]
    assert all(line["handed"] == line["pledged"] for line in done["lines"])
    again = client.post("/api/donations/confirm", json={"note": note["note"]}).get_json()["donation"]
    assert again == done


def test_confirm_unknown_note_is_explicit():
    client = delivery.application.test_client()
    response = client.post("/api/donations/confirm", json={"note": "DN-000000000000"})
    assert response.status_code == 404
    assert response.get_json()["code"] == "UNKNOWN_DONATION_NOTE"


def test_pledge_rejects_invalid_capacity():
    client = delivery.application.test_client()
    for data in ({"capacity": 0}, {"capacity": 101}, {"capacity": "X"}, [1], {"capacity": 5, "x": 1}):
        response = client.post("/api/donations/pledge", json=data)
        assert response.status_code == 400
        assert response.get_json()["code"] == "INVALID_DONATION"


def test_pledged_inventory_is_not_double_booked():
    client = delivery.application.test_client()
    note = client.post("/api/donations/pledge", json={}).get_json()["donation"]
    pledged = {line["lot"]: line["pledged"] for line in note["lines"]}
    assert pledged
    result = client.post("/api/scenario", json={"capacity": 100}).get_json()
    for row in result["rows"]:
        assert row["units"] + pledged.get(row["lot"], 0) <= row["at_risk"]
    reasons = {row["lot"]: row["reason"] for row in result["rows"]}
    assert reasons["炉-28-03"] == "捐赠承诺占用"


def test_issued_note_survives_markdown_recalculation():
    client = delivery.application.test_client()
    note = client.post("/api/donations/pledge", json={}).get_json()["donation"]
    recalculated = client.post("/api/scenario", json={"capacity": 100}).get_json()["donation"]
    assert recalculated == note
    refreshed = client.get("/api/overview").get_json()["donation"]
    assert refreshed == note


def test_donation_stage_evidence_is_listed():
    client = delivery.application.test_client()
    stage = client.get("/api/stages/donation_pledge").get_json()
    assert stage["title"] == "捐赠承诺"
    assert stage["records"]
    assert client.get("/api/stages/donation_pledge").status_code == 200
