#!/bin/sh
set -eu

version="$1"
expected_sha1="$2"
destination="$3"
jar="spark-connect_2.13-${version}.jar"
path="org/apache/spark/spark-connect_2.13/${version}/${jar}"
mirrors="${SPARK_CONNECT_MIRRORS:-https://repo1.maven.org/maven2 https://maven-central.storage-download.googleapis.com/maven2}"

for base in ${mirrors}; do
    if curl -fsSL --retry 3 --retry-all-errors --retry-delay 5 "${base}/${path}" -o "${destination}/${jar}.part"; then
        if echo "${expected_sha1}  ${destination}/${jar}.part" | sha1sum -c -; then
            mv "${destination}/${jar}.part" "${destination}/${jar}"
            echo "Fetched ${jar} from ${base}"
            exit 0
        fi
        echo "Checksum mismatch for ${jar} from ${base}" >&2
    else
        echo "Download of ${jar} failed from ${base}" >&2
    fi
    rm -f "${destination}/${jar}.part"
done

echo "FATAL: ${jar} could not be fetched with SHA-1 ${expected_sha1} from: ${mirrors}" >&2
exit 1
