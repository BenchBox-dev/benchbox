#!/usr/bin/env bash
cd "${1:-/opt/apache-doris/fe/log}" || exit 1
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT

zcat -f fe.audit.log* 2>/dev/null | awk -v empty="$work/empty" -v other="$work/other" -v ids="$work/ids" -v reads="$work/reads" '
function field(name,    start, rest) {
  start = index($0, "|" name "=")
  if (!start) return ""
  rest = substr($0, start + length(name) + 2)
  if (match(rest, /\|[A-Za-z]+(\([A-Za-z]+\))?=/)) rest = substr(rest, 1, RSTART - 1)
  return rest
}
index($0, "|State=ERR|") {
  statement = ""
  start = index($0, "|Stmt=")
  if (start) statement = substr($0, start + 6)
  gsub(/\047([^\047\\]|\\.)*\047/, "\047?\047", statement)
  gsub(/"([^"\\]|\\.)*"/, "\"?\"", statement)
  message = field("ErrorMessage")
  line = sprintf("%s QueryId=%s Db=%s StmtType=%s ErrorCode=%s ErrorMessage=%s Stmt=%s",
    field("Timestamp"), field("QueryId"), field("Db"), field("StmtType"), field("ErrorCode"),
    substr(message, 1, 500), substr(statement, 1, 600))
  if (message ~ /detailMessage = *$/) {
    print line > empty
    print field("QueryId") > ids
  } else {
    print line > other
    if (tolower(statement) ~ /^ *(select|show|desc)/) print field("QueryId") > reads
  }
}
'
touch "$work/empty" "$work/other" "$work/ids" "$work/reads"

echo "failed statements in audit: $(cat "$work/empty" "$work/other" | wc -l | tr -d ' ')"
echo "failed with an empty message: $(wc -l < "$work/empty" | tr -d ' ')"
sort "$work/empty" | tail -20
echo "latest other failed statements:"
sort "$work/other" | tail -40

traces() {
  zcat -f fe.log* fe.warn.log* 2>/dev/null
}

redact() {
  sed -E \
    -e "/[Ss]tmt|SQL|[Ss]ql/s/'([^'\\\\]|\\\\.)*'/'?'/g" \
    -e 's/([Pp]assword|PASSWORD|IDENTIFIED BY)([ =:]+)[^ ,)|]+/\1\2?/g' |
    cut -c1-400
}

cat "$work/ids" "$work/reads" | awk 'NF && !seen[$0]++' | head -10 | while read -r id; do
  echo "=== $id"
  traces | grep -A60 -F "$id" | head -120 | redact
done

if [ ! -s "$work/empty" ]; then
  echo "no empty message in audit; latest frontend exceptions:"
  zcat -f fe.warn.log* 2>/dev/null | grep -A30 "Exception" | tail -80 | redact
fi
