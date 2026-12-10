"""Install the document bucket's lifecycle rules (idempotent; run once).

- ``expire-orphan-uploads``: deletes objects still tagged
  ``lifecycle=orphan`` a day after upload. Every browser upload is born
  with that tag (``file_storage.generate_upload_url``) and loses it when a
  row references it (``file_storage.retain``), so only uploads nothing
  ever used are reaped.
- ``abort-incomplete-multipart``: drops multipart uploads left unfinished
  for a day, bucket-wide.

Replaces the bucket's whole lifecycle configuration with these two rules.

Usage:
    uv run python -m scripts.setup_bucket_lifecycle
"""

import json

from app.services.file_storage import ORPHAN_TAG, SESSION_FILE_POLICY, _ops_client


def main() -> None:
    bucket = SESSION_FILE_POLICY.bucket_name
    key, value = ORPHAN_TAG
    client = _ops_client()
    client.put_bucket_lifecycle_configuration(
        Bucket=bucket,
        LifecycleConfiguration={
            "Rules": [
                {
                    "ID": "expire-orphan-uploads",
                    "Status": "Enabled",
                    "Filter": {"Tag": {"Key": key, "Value": value}},
                    "Expiration": {"Days": 1},
                },
                {
                    "ID": "abort-incomplete-multipart",
                    "Status": "Enabled",
                    "Filter": {"Prefix": ""},
                    "AbortIncompleteMultipartUpload": {"DaysAfterInitiation": 1},
                },
            ]
        },
    )
    rules = client.get_bucket_lifecycle_configuration(Bucket=bucket)["Rules"]
    print(f"{bucket}:")
    print(json.dumps(rules, indent=2, default=str))


if __name__ == "__main__":
    main()
