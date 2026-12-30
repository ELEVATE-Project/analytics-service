"""
tools/test_dots_s3_access.py: reading an existing object (--read-key) must not load the whole object into memory.
Pure test: boto3's session is replaced by a fake, no network, SYNTHETIC bytes only.
"""
import importlib.util
import io
from pathlib import Path

import pytest

TOOL = Path(__file__).resolve().parents[1] / "tools" / "test_dots_s3_access.py"
spec = importlib.util.spec_from_file_location("dots_s3_access_under_test", TOOL)
tool = importlib.util.module_from_spec(spec)
spec.loader.exec_module(tool)

SIZE = 3 * 1024 * 1024 + 5


class _Body:
    def __init__(self, data):
        self._data, self.read_sizes, self.closed = io.BytesIO(data), [], False

    def read(self, amount=None):
        self.read_sizes.append(amount)
        return self._data.read() if amount is None else self._data.read(amount)

    def close(self):
        self.closed = True


class _S3:
    def __init__(self):
        self.big = _Body(b"x" * SIZE)

    def put_object(self, **kwargs):
        self.written = kwargs["Body"]

    def list_objects_v2(self, **kwargs):
        return {"Contents": []}

    def get_object(self, Bucket, Key):
        return {"Body": self.big if Key == "big-object" else _Body(self.written)}

    def delete_object(self, **kwargs):
        pass


def test_an_existing_object_is_read_in_bounded_chunks_and_its_body_is_closed(monkeypatch):
    boto3 = pytest.importorskip("boto3")
    s3 = _S3()

    class Session:
        def __init__(self, **kwargs):
            pass

        def client(self, name, config=None):
            if name == "sts":
                return type("Sts", (), {"get_caller_identity": lambda self: {"Arn": "arn:aws:iam::0:user/synthetic"}})()
            return s3
    monkeypatch.setattr(boto3.session, "Session", Session)
    monkeypatch.setattr(tool, "load_keys", lambda path: ("AKIA0000EXAMPLE0000", "synthetic-secret"))
    results = tool.check_environment("dev", Path("unused"), "bucket", "ap-south-1", "access-check", False, "big-object")
    ok, message = results["read existing"]
    assert ok is True and f"read {SIZE} bytes" in message
    assert None not in s3.big.read_sizes and max(s3.big.read_sizes) <= 1024 * 1024      # never a read of the whole object
    assert s3.big.closed is True
