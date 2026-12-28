from __future__ import annotations

import hashlib
import subprocess
import sys
from importlib import metadata
from pathlib import Path

REPOSITORY = "https://repo.maven.apache.org/maven2"
VERSIONS = ("4.2.0", "2.13.18", "4.5.0")
JARS = {
    "io.delta:delta-spark_4.2_2.13:4.5.0": "dd63709ea5bb180e0ae1e4dd263b6fddf07a61d1e270064ac1752f99581c67e8",
    "io.delta:delta-storage:4.5.0": "995fb0ddb2b4bcbde287abe5094d75fb460df5b3e343e2a7bb2accd6b838a25e",
    "io.delta:delta-kernel-api:4.5.0": "d691474c217718b14bcfcbd9c9dea93fea5f42dff8b660db9a523dcff5c9488f",
    "io.delta:delta-kernel-defaults:4.5.0": "bce0b1bd18f23084608814d0ad899abc1d8665a31e878796d12339a486c05514",
    "io.delta:delta-kernel-unitycatalog:4.5.0": "0ac854e2f09da48419b2852c56cd850fa70d8776fd45693b8174a95eb79f8044",
    "io.unitycatalog:unitycatalog-client:0.8.0": "c1a4f5b4446807c11be78f2da6ac73d6592d834d25a07f73643922b9dd027724",
    "io.unitycatalog:unitycatalog-hadoop:0.8.0": "a4d1a4198f81023fd9947e7ed021c75ba6a1145d6829ab03cc1b92eba56ded9d",
    "javax.annotation:javax.annotation-api:1.3.2": "e04ba5195bcd555dc95650f7cc614d151e4bcd52d29a10b8aa2197f3ab89ab9b",
    "com.fasterxml.jackson.datatype:jackson-datatype-jdk8:2.15.4": "3efb9d55b62f50e64b11fe00625800285fef8781736b80bd206677fb56040aac",
}


def cache_key() -> str:
    spark = metadata.distribution("pyspark")
    scala_jars = list(spark.locate_file("pyspark/jars").glob("scala-library-*.jar"))
    if len(scala_jars) != 1:
        raise SystemExit(f"Expected one PySpark Scala library, found {scala_jars}")
    scala = scala_jars[0].stem.removeprefix("scala-library-")
    delta = metadata.version("delta-spark")
    if (spark.version, scala, delta) != VERSIONS:
        raise SystemExit(f"Expected Spark/Scala/Delta {VERSIONS}, found {(spark.version, scala, delta)}")
    fingerprint = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()
    return f"spark-{spark.version}-scala-{scala}-delta-{delta}-{fingerprint}"


def verified_jar(directory: Path, coordinate: str, digest: str, repository: str = REPOSITORY) -> Path:
    group, artifact, version = coordinate.split(":")
    jar = directory / f"{artifact}-{version}.jar"
    url = f"{repository}/{group.replace('.', '/')}/{artifact}/{version}/{jar.name}"
    part = jar.with_suffix(".jar.part")
    try:
        source = jar
        if not jar.exists():
            source = part
            print(f"Fetching {coordinate} from {url}", file=sys.stderr)
            result = subprocess.run(
                ["curl", "-fsSL", "--retry", "2", "--retry-delay", "1", "--max-time", "60", "-o", str(part), url],
                check=False,
            )
            if result.returncode:
                raise SystemExit(f"Failed to fetch {coordinate} from {url}")
        with source.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise SystemExit(f"SHA-256 mismatch for {coordinate} from {url} at {source}")
        if source == part:
            part.replace(jar)
        return jar
    finally:
        part.unlink(missing_ok=True)


if __name__ == "__main__":
    key = cache_key()
    if sys.argv[1] == "--key":
        print(f"key={key}")
    else:
        directory = Path(sys.argv[1])
        directory.mkdir(parents=True, exist_ok=True)
        paths = [str(verified_jar(directory, coordinate, digest)) for coordinate, digest in JARS.items()]
        print(f"PYSPARK_SUBMIT_ARGS=--jars {','.join(paths)} pyspark-shell")
