#!/bin/sh
set -eu

destination="$1"
jars="f11171c7d23ce8a7dc8cb4d992fe10dc078e9141 io/delta/delta-spark_4.0_2.13/4.4.1/delta-spark_4.0_2.13-4.4.1.jar
ce279a7cd728b5df6dc5d568254bdc0058ffe6b4 io/delta/delta-storage/4.4.1/delta-storage-4.4.1.jar
3389333dbc0913cda2bda85e836c681aa297a0db io/delta/delta-kernel-api/4.4.1/delta-kernel-api-4.4.1.jar
a2ef3ed1aed2973a7496ef4e3e2942fbbccd3f90 io/delta/delta-kernel-defaults/4.4.1/delta-kernel-defaults-4.4.1.jar
3eccb63f02464a54d4ed312f1491936907b83705 io/delta/delta-kernel-unitycatalog/4.4.1/delta-kernel-unitycatalog-4.4.1.jar
ff00daaa50d591bbae9a94c200e2c0d23372b5f0 io/unitycatalog/unitycatalog-client/0.6.0/unitycatalog-client-0.6.0.jar
197bbc873cf0ad806b70896b607cc95e8c52e68b io/unitycatalog/unitycatalog-hadoop/0.6.0/unitycatalog-hadoop-0.6.0.jar"
mirrors="${MAVEN_MIRRORS:-https://repo1.maven.org/maven2 https://maven-central.storage-download.googleapis.com/maven2}"

printf '%s\n' "${jars}" | while read -r expected_sha1 path; do
    jar="${path##*/}"
    fetched=""
    for base in ${mirrors}; do
        if curl -fsSL --retry 3 --retry-all-errors --retry-delay 5 "${base}/${path}" -o "${destination}/${jar}.part" &&
            echo "${expected_sha1}  ${destination}/${jar}.part" | sha1sum -c -; then
            mv "${destination}/${jar}.part" "${destination}/${jar}"
            echo "Fetched ${jar} from ${base}"
            fetched=1
            break
        fi
        rm -f "${destination}/${jar}.part"
    done
    if [ -z "${fetched}" ]; then
        echo "FATAL: ${jar} could not be fetched with SHA-1 ${expected_sha1} from: ${mirrors}" >&2
        exit 1
    fi
done
