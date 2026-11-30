import hashlib
import io
import json
import zipfile

from click.testing import CliRunner

from sim.cli import main
from sim.mph_inventory import inventory

ORIGIN = "https://store.example:8443"
MEMBER = b"saved model contents"


def fixture():
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("./normal/solved.mph", MEMBER)
    data = buffer.getvalue()
    row = {"bucket": "sample", "key": "run/archive.zip", "bytes": len(data), "etag": '"same"',
           "member": "normal/solved.mph", "url": ORIGIN + "/sample/run/archive.zip?signed=secret"}
    return row, data


class Response(io.BytesIO):
    status = 206


def opener_for(data, *, etag='"same"'):
    def opener(request, *, timeout):
        assert timeout == 30
        assert request.get_header("If-match") == '"same"'
        lower, upper = map(int, request.get_header("Range").removeprefix("bytes=").split("-"))
        response = Response(data[lower:upper + 1])
        response.headers = {"Content-Range": f"bytes {lower}-{upper}/{len(data)}",
                            "Content-Length": str(upper - lower + 1), "ETag": etag}
        return response
    return opener


def test_batch_reuses_version_bound_archive_receipt_and_hashes_member():
    row, data = fixture()
    outer = {name: row[name] for name in ("bucket", "key", "bytes", "etag")}
    archive_digest = hashlib.sha256(data).hexdigest()
    receipt = {**outer, "archive_sha256": archive_digest, "evidence": "retained/run/receipt.json"}
    first, second = inventory([row, row], receipts=[receipt], origin=ORIGIN, row_budget=2*len(data),
                              batch_budget=2*len(data), open_url=opener_for(data))
    for result in [first, second]:
        assert result["scan_complete"]
        assert result["uncompressed_bytes"] == len(MEMBER)
        assert result["sha256"] == hashlib.sha256(MEMBER).hexdigest()
        assert result["archive_sha256"] == archive_digest
        assert result["archive_sha256_source"]["type"] == "verified_receipt"
        assert result["read_bytes"] == len(data)
        assert "secret" not in json.dumps(result)


def test_budget_exhaustion_preserves_rows_and_rejects_wrong_origin_key_and_version():
    row, data = fixture()
    partial, invalid = inventory([row, "bad json"], origin=ORIGIN, row_budget=2, batch_budget=4,
                                 open_url=opener_for(data))
    assert partial["status"] == "partial"
    assert partial["read_bytes"] == 0
    assert invalid["status"] == "invalid"
    assert not invalid["scan_complete"]
    conflict, = inventory([row], origin=ORIGIN, row_budget=1000, batch_budget=1000,
                          open_url=opener_for(data, etag='"changed"'))
    assert conflict["reason"] == "object_version_changed"
    wrong_key = {**row, "url": ORIGIN + "/sample/other/run/archive.zip?signed=secret"}
    conflict, = inventory([wrong_key], origin=ORIGIN, row_budget=1000, batch_budget=1000,
                          open_url=opener_for(data))
    assert conflict["reason"] == "url_object_key_mismatch"


def test_cli_jsonl_from_stdin_includes_incomplete_row():
    row, _ = fixture()
    run = CliRunner().invoke(main, ["inventory", "mph", "-", "--origin", ORIGIN, "--batch-budget", "0"],
                             input=json.dumps(row) + "\n")
    assert run.exit_code == 2
    data = json.loads(run.stdout)
    assert data["key"] == row["key"]
    assert data["member"] == row["member"]
    assert data["reason"] == "read_budget_exhausted"
