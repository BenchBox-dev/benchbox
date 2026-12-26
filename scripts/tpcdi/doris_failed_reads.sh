#!/usr/bin/env bash
cd /opt/apache-doris/fe/log
zcat -f fe.audit.log* | grep "State=ERR" | grep -F "FROM exchanged" | tee /tmp/failed.log | cut -c1-2000 | head -20
echo "failed reads in audit: $(wc -l < /tmp/failed.log)"
grep -o "QueryId=[^|]*" /tmp/failed.log | cut -d= -f2 | head -5 | while read -r id; do
  echo "=== $id"
  zcat -f fe.log* fe.warn.log* | grep -A60 -F "$id" | head -200
done
