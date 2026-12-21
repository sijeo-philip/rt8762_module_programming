"""The reference app's read-only box view (the box's own record of this station's blocks)."""
import io
import json
import urllib.error

from reference.app import BOX_VIEW_UNAVAILABLE, box_view_text, fetch_box_view

REPLY = {
    "station_code": "ST-01", "block_id": 12, "remaining": 980, "low_water": False,
    "open_block": {"block_id": 12, "range_start": "AA:00:00:00:00:00", "range_end": "AA:00:00:00:03:E7", "remaining": 980},
    "reserve_block": {"block_id": 13, "range_start": "AA:00:00:00:03:E8", "range_end": "AA:00:00:00:07:CF"},
    "active_holds": 1, "last_batch_at": None, "server_time": "2026-10-30T00:00:00Z",
}


def test_reads_and_shows_the_box_view():
    seen = {}

    def opener(req, timeout):
        seen["url"], seen["auth"] = req.full_url, req.get_header("Authorization")
        return io.BytesIO(json.dumps(REPLY).encode())

    view = fetch_box_view("http://box:3002/", "k-123", opener=opener)
    assert seen == {"url": "http://box:3002/api/v1/station/status", "auth": "Bearer k-123"}
    text = box_view_text(view)
    assert "current 12" in text and "980 left" in text
    assert "reserve 13" in text and "AA:00:00:00:03:E8" in text
    assert "active holds 1" in text


def test_box_without_blocks():
    text = box_view_text({**REPLY, "open_block": None, "reserve_block": None, "active_holds": 0})
    assert "current none" in text and "reserve none" in text


def test_failure_shows_unavailable():
    def opener(req, timeout):
        raise urllib.error.URLError("refused")

    assert fetch_box_view("http://box:3002", "k", opener=opener) is None
    assert box_view_text(None) == BOX_VIEW_UNAVAILABLE == "Box view: unavailable"
