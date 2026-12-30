#!/usr/bin/env python3
"""
Checks that the DOTS IAM users (dev and prod) can WRITE and READ their S3 bucket.

Standalone script, not a pytest test: it calls AWS, so it only runs when you start it. Nothing in `tests/` (and so
nothing in CI) imports it. The access keys are read from the two CSV files that AWS gives out ("Access key ID,Secret
access key") when the script runs. The secret is never printed, logged or stored; only the last 4 characters of the
key id are shown.

What it does for each chosen environment (all of it inside ONE prefix of the bucket, default "access-check/"):
  1. identity : STS GetCallerIdentity, proves the key is valid and shows which IAM user it belongs to
  2. write    : PutObject of one tiny text marker (no personal data)
  3. list     : ListObjectsV2 under the prefix
  4. read     : GetObject of the marker it just wrote, content compared
  5. read     : optional GetObject of an existing object (--read-key), for a read-only key or to test real data access
  6. delete   : DeleteObject of the marker (skipped with --keep); if that is denied the marker stays and its key is shown

Run it (from the repository root; `pip install boto3` if it is missing):

  export DOTS_DEV_BUCKET=<dev bucket name>
  export DOTS_PROD_BUCKET=<prod bucket name>
  python3 tools/test_dots_s3_access.py --env dev
  python3 tools/test_dots_s3_access.py --env prod
  python3 tools/test_dots_s3_access.py --env both --region ap-south-1

Exit code: 0 when every chosen environment can write and read, 1 when one cannot, 2 for a setup problem (missing
bucket, key file or boto3).
"""
import argparse
import csv
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_KEY_FILES = {
    "dev": ROOT / "DOTS_AWS_keys" / "dev-dots-1mv-sl_accessKeys.csv",
    "prod": ROOT / "DOTS_AWS_keys" / "prod-dots-1mv-sl_accessKeys.csv",
}
DEFAULT_REGION = "ap-south-1"
DEFAULT_PREFIX = "access-check"

HINTS = {
    "AccessDenied": "the IAM user has no permission for this action on this bucket or prefix",
    "InvalidAccessKeyId": "the access key id is not known to AWS (wrong key, or the key was deleted)",
    "InvalidClientTokenId": "the access key id is not known to AWS (wrong key, or the key was deleted)",
    "SignatureDoesNotMatch": "the secret does not belong to this access key id",
    "NoSuchBucket": "the bucket name is wrong or the bucket is in another account",
    "PermanentRedirect": "the bucket is in another region: pass --region",
    "AuthorizationHeaderMalformed": "the bucket is in another region: pass --region",
    "301": "the bucket is in another region: pass --region",
    "403": "the IAM user has no permission for this action on this bucket or prefix",
    "ExpiredToken": "the credentials have expired",
}


def load_keys(path: Path) -> Tuple[str, str]:
    """(access key id, secret) from an AWS access-key CSV. Raises ValueError when the file has no usable key."""
    with open(path, newline="", encoding="utf-8-sig") as handle:
        rows = list(csv.DictReader(handle))
    if len(rows) == 0:
        raise ValueError(f"{path.name} has no key row")
    row = {str(k).strip().lower(): (v or "").strip() for k, v in rows[0].items() if k is not None}
    key_id = row.get("access key id", "")
    secret = row.get("secret access key", "")
    if key_id == "" or secret == "":
        raise ValueError(f"{path.name} must have the columns 'Access key ID' and 'Secret access key', both filled")
    return key_id, secret


def mask(key_id: str) -> str:
    return "****" + key_id[-4:] if len(key_id) > 4 else "****"


def error_code(exc: Exception) -> str:
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        code = response.get("Error", {}).get("Code")
        if code:
            return str(code)
    return type(exc).__name__


def describe(exc: Exception) -> str:
    code = error_code(exc)
    hint = HINTS.get(code)
    return f"{code}: {hint}" if hint else code


Result = Tuple[Optional[bool], str]     # (True = worked, False = failed, None = not tried), detail


def check_environment(name: str, key_file: Path, bucket: str, region: str, prefix: str, keep: bool,
                      read_key: Optional[str]) -> Dict[str, Result]:
    import boto3
    from botocore.config import Config

    key_id, secret = load_keys(key_file)
    session = boto3.session.Session(aws_access_key_id=key_id, aws_secret_access_key=secret, region_name=region)
    config = Config(retries={"max_attempts": 2}, connect_timeout=10, read_timeout=20)
    s3 = session.client("s3", config=config)
    results: Dict[str, Result] = {}

    try:
        who = session.client("sts", config=config).get_caller_identity()
        results["identity"] = (True, f"key {mask(key_id)} is {who['Arn']}")
    except Exception as exc:  # noqa: BLE001 - every failure is a result, not a crash
        results["identity"] = (False, describe(exc))

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    key = f"{prefix.strip('/')}/access-check-{name}-{stamp}-{uuid.uuid4().hex[:8]}.txt"
    body = f"DOTS S3 access check ({name}) at {stamp}\n".encode("utf-8")

    try:
        s3.put_object(Bucket=bucket, Key=key, Body=body, ContentType="text/plain")
        results["write"] = (True, f"put s3://{bucket}/{key}")
        written = True
    except Exception as exc:  # noqa: BLE001
        results["write"] = (False, describe(exc))
        written = False

    try:
        listing = s3.list_objects_v2(Bucket=bucket, Prefix=prefix.strip("/") + "/", MaxKeys=5)
        names = [item["Key"] for item in listing.get("Contents", [])]
        results["list"] = (True, f"{len(names)} object(s) listed under {prefix.strip('/')}/" +
                           (f": {', '.join(names[:3])}" if names else ""))
    except Exception as exc:  # noqa: BLE001
        results["list"] = (False, describe(exc))

    if written:
        try:
            got = s3.get_object(Bucket=bucket, Key=key)["Body"].read()
            results["read"] = (got == body, "content matches what was written" if got == body
                               else "the object was read but its content differs")
        except Exception as exc:  # noqa: BLE001
            results["read"] = (False, describe(exc))
    else:
        results["read"] = (None, "not tried: nothing was written (use --read-key to test reading an existing object)")

    if read_key is not None:
        try:
            # in 1 MiB chunks and the body is closed: an existing object can be large, and only its size is wanted
            body = s3.get_object(Bucket=bucket, Key=read_key)["Body"]
            size = 0
            try:
                for chunk in iter(lambda: body.read(1024 * 1024), b""):
                    size += len(chunk)
            finally:
                body.close()
            results["read existing"] = (True, f"read {size} bytes of s3://{bucket}/{read_key}")
        except Exception as exc:  # noqa: BLE001
            results["read existing"] = (False, describe(exc))

    if written and not keep:
        try:
            s3.delete_object(Bucket=bucket, Key=key)
            results["delete"] = (True, "marker removed")
        except Exception as exc:  # noqa: BLE001
            results["delete"] = (False, f"{describe(exc)} (the marker stays at s3://{bucket}/{key})")
    elif written:
        results["delete"] = (None, f"kept: s3://{bucket}/{key}")
    return results


def can_write(results: Dict[str, Result]) -> bool:
    return results.get("write", (False, ""))[0] is True


def can_read(results: Dict[str, Result]) -> bool:
    return results.get("read", (None, ""))[0] is True or results.get("read existing", (None, ""))[0] is True


def print_results(name: str, bucket: str, results: Dict[str, Result]) -> None:
    print(f"\n=== {name.upper()}  bucket: {bucket} ===")
    marks = {True: "OK    ", False: "FAILED", None: "-     "}
    for step, (ok, detail) in results.items():
        print(f"  {marks[ok]} {step:<14} {detail}")
    print(f"  --> WRITE: {'yes' if can_write(results) else 'NO'}    READ: {'yes' if can_read(results) else 'NO'}")


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Check write and read access of the DOTS dev and prod S3 users.")
    parser.add_argument("--env", choices=("dev", "prod", "both"), required=True,
                        help="which environment to test (prod writes one tiny marker object, so it is always explicit)")
    parser.add_argument("--dev-bucket", default=os.environ.get("DOTS_DEV_BUCKET", ""), help="default: $DOTS_DEV_BUCKET")
    parser.add_argument("--prod-bucket", default=os.environ.get("DOTS_PROD_BUCKET", ""), help="default: $DOTS_PROD_BUCKET")
    parser.add_argument("--dev-keys", type=Path, default=DEFAULT_KEY_FILES["dev"], help="access-key CSV of the dev user")
    parser.add_argument("--prod-keys", type=Path, default=DEFAULT_KEY_FILES["prod"], help="access-key CSV of the prod user")
    parser.add_argument("--region", default=os.environ.get("DOTS_AWS_REGION", DEFAULT_REGION))
    parser.add_argument("--prefix", default=DEFAULT_PREFIX, help="the only prefix written to (default: %(default)s)")
    parser.add_argument("--read-key", default=None, help="also read this existing object key from each chosen bucket")
    parser.add_argument("--keep", action="store_true", help="do not delete the marker object after the check")
    args = parser.parse_args(argv)

    try:
        import boto3  # noqa: F401
    except ImportError:
        print("boto3 is not installed: run `python3 -m pip install boto3`", file=sys.stderr)
        return 2

    chosen = ["dev", "prod"] if args.env == "both" else [args.env]
    buckets = {"dev": args.dev_bucket.strip(), "prod": args.prod_bucket.strip()}
    key_files = {"dev": args.dev_keys, "prod": args.prod_keys}
    for name in chosen:
        if buckets[name] == "":
            print(f"no {name} bucket: pass --{name}-bucket or set DOTS_{name.upper()}_BUCKET", file=sys.stderr)
            return 2
        if not key_files[name].is_file():
            print(f"{name} key file not found: {key_files[name]}", file=sys.stderr)
            return 2

    exit_code = 0
    for name in chosen:
        try:
            results = check_environment(name, key_files[name], buckets[name], args.region, args.prefix,
                                        args.keep, args.read_key)
        except ValueError as exc:
            print(f"{name}: {exc}", file=sys.stderr)
            return 2
        print_results(name, buckets[name], results)
        if not (can_write(results) and can_read(results)):
            exit_code = 1
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
