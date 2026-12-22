<!-- Copyright 2026 Joe Harris / BenchBox Project. Licensed under the MIT License. -->

# Cleaning up uploaded datasets

BenchBox uploads each dataset to its own folder, `{root}/{fingerprint}/`, with a `_benchbox.json` manifest.
These folders build up. BenchBox never removes them by itself.

## List and delete

```bash
benchbox uploads s3://my-bucket/benchbox-staging
benchbox uploads s3://my-bucket/benchbox-staging --delete 0123456789abcdef
```

`ROOT_URI` is the folder that directly contains the dataset folders. Without `--delete`, nothing changes.

`--delete` takes one fingerprint and can be repeated. There is no delete-all and no pattern. BenchBox asks for
confirmation; scripts must pass `--yes`.

Only the files listed in the manifest are deleted, then the manifest. Other files are reported and left in place.
A folder with a missing or unsafe manifest is refused; check it and remove it with your storage tools. If a delete
stops part way, run the same command again before your next benchmark run: until it finishes, the manifest is still
there and BenchBox treats the folder as complete.

External tables may still use a folder. BenchBox does not check or change catalogs or databases, so drop or repoint
those tables yourself.

## Alternative: expiry rules on the bucket

Your storage service can delete old objects for you. Apply the rule only to the staging prefix, and pick an age
longer than you keep using a dataset:

- Amazon S3: an [S3 Lifecycle expiration rule](https://docs.aws.amazon.com/AmazonS3/latest/userguide/object-lifecycle-mgmt.html)
  filtered to the prefix.
- Google Cloud Storage: an [Object Lifecycle Management](https://cloud.google.com/storage/docs/lifecycle) `Delete`
  rule with `age` and `matchesPrefix` conditions.
- Azure Blob Storage and ADLS Gen2: a
  [lifecycle management policy](https://learn.microsoft.com/azure/storage/blobs/lifecycle-management-overview)
  with a prefix filter.

DBFS has no expiry rules; use `benchbox uploads`.

Expiry rules count each object's age separately and do not know about external tables. A rule can remove part of a
dataset while the manifest still exists, and BenchBox then skips the upload of that dataset. Run with
`--force upload` to upload it again.
