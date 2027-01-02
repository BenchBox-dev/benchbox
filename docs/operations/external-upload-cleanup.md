<!-- Copyright 2026 Joe Harris / BenchBox Project. Licensed under the MIT License. -->

# Cleaning up uploaded datasets

BenchBox uploads each dataset to its own folder, `{root}/{fingerprint}/`, with a `_benchbox.json` manifest.
These folders build up. BenchBox never removes them by itself.

## List and delete

```bash
benchbox uploads s3://my-bucket/benchbox-staging
benchbox uploads s3://my-bucket/benchbox-staging --delete 0123456789abcdef
```

`ROOT_URI` is the folder that directly contains the dataset folders. Managed Spark platforms (such as Glue, EMR
Serverless and Dataproc) use the staging location itself. Redshift, Athena, Synapse, BigQuery and ClickHouse Cloud add
`datasets`, for example `s3://my-bucket/benchbox-staging/datasets`. If you give the folder above, BenchBox prints the
right one. Without `--delete`, nothing changes.

`--delete` takes one fingerprint and can be repeated. There is no delete-all and no pattern. BenchBox asks for
confirmation; scripts must pass `--yes`.

Only the files listed in the manifest are deleted, then the manifest. Other files are reported and left in place.
If a listed file changed after the upload, nothing in that folder is deleted: move or remove the changed file, or
upload the dataset again, then repeat the command. BenchBox checks again just before it deletes.
A folder with a missing or unsafe manifest is refused; check it and remove it with your storage tools. If a delete
stops part way, BenchBox reports how far it got; run the same command again to finish. The next benchmark run that
needs the dataset finds the missing files and uploads it again. Do not delete a dataset while a benchmark is using it.

External tables may still use a folder. BenchBox does not check or change catalogs or databases, so drop or repoint
those tables yourself. If you leave such a table in place, BenchBox can no longer show that it made it: a later external
run that needs a different table stops until you drop it. The exception is an AWS Glue table marked `benchbox_managed`
that records the current benchmark's name, which can still be replaced. Older versions wrote the mark without a
benchmark name: such a table needs a manifest in its folder that names the current benchmark, so drop it once if that
folder is gone.

## How BenchBox detects a changed file

The manifest records each file's size and the identity that the storage listing returned after the upload:

| Storage | Identity |
|---|---|
| Amazon S3 | ETag |
| Google Cloud Storage | Generation |
| Azure Blob Storage and ADLS Gen2 | ETag |
| DBFS and Databricks volumes | Modification time |
| Local folder | Modification time |

BenchBox compares both before it reuses an upload and before it deletes one. If a file changed, the next load uploads
the dataset again. A modification time does not describe the content, so a change that keeps the size and the
modification time is not detected. Manifests from older BenchBox versions have no identities: BenchBox compares those
files by size only and says so. `--force upload` records the identities.

A load, forced or not, stops before it writes anything if the dataset folder holds files that BenchBox did not upload.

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
dataset. BenchBox checks that every file is still there before it reuses an upload, so the next load uploads that
dataset again, but a table queried without a new load can return too few rows.
