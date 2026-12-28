#!/usr/bin/env bash
cd "${1:-/opt/apache-doris/fe/log}" || exit 1
work=$(mktemp -d) || exit 1
trap 'rm -rf "$work"' EXIT
touch "$work/empty" "$work/other"

filter() {
  awk -v mode="$1" -v empty="$work/empty" -v other="$work/other" -v ids="$work/ids" '
  function quoted(s) {
    gsub(/\047([^\047\\]|\\.)*\047|"([^"\\]|\\.)*"/, "?", s)
    sub(/[\047"].*/, "?", s)
    return s
  }
  function statement(s,    out, before) {
    s = quoted(s)
    while (match(s, /[0-9]+(\.[0-9]+)?/)) {
      before = RSTART > 1 ? substr(s, RSTART - 1, 1) : substr(out, length(out), 1)
      out = out substr(s, 1, RSTART - 1) (before ~ /[A-Za-z_]/ ? substr(s, RSTART, RLENGTH) : "?")
      s = substr(s, RSTART + RLENGTH)
    }
    return out s
  }
  function message_text(s,    head, upper) {
    if (match(s, /^errCode = [0-9]+, detailMessage = /)) {
      head = substr(s, 1, RLENGTH)
      s = substr(s, RLENGTH + 1)
    }
    upper = toupper(s)
    if (match(upper, /SELECT .* FROM |INSERT +(INTO|OVERWRITE) |UPDATE .* SET |DELETE +FROM |CREATE +TABLE /))
      s = substr(s, 1, RSTART - 1) "<sql omitted>"
    s = quoted(s)
    gsub(/([Pp]assword|PASSWORD|IDENTIFIED BY)[ =:]+[^ ,)|]+/, "password=?", s)
    return head statement(s)
  }
  function trace_line(s,    head, rest) {
    if (match(s, /^[ \t]+at [A-Za-z0-9_$.\/<>]+\([A-Za-z0-9_$. :]*\)|^[ \t]+\.\.\. [0-9]+ more/))
      return substr(s, 1, RLENGTH)
    if (s ~ /^(RuntimeLogger )?[0-9][0-9][0-9][0-9]-/ && match(s, /\[[A-Za-z0-9_$.<>]+\(\):[0-9]+\]/))
      return substr(s, 1, RSTART + RLENGTH - 1)
    if (match(s, /^(Caused by: )?([A-Za-z_$][A-Za-z0-9_$]*\.)+[A-Za-z0-9_$]*(Exception|Error)/)) {
      head = substr(s, 1, RLENGTH)
      rest = substr(s, RLENGTH + 1)
      if (rest ~ /^(: errCode = [0-9]+, detailMessage =)? *$/) return s
      return head ": <message omitted>"
    }
    return ""
  }
  function field(name,    start, rest) {
    start = index($0, "|" name "=")
    if (!start) return ""
    rest = substr($0, start + length(name) + 2)
    if (match(rest, /\|[A-Za-z]+(\([A-Za-z]+\))?=/)) rest = substr(rest, 1, RSTART - 1)
    return rest
  }
  BEGIN {
    if (mode == "trace") while ((getline id < ids) > 0) wanted[++count] = id
  }
  mode == "audit" {
    if (!index($0, "|State=ERR|")) next
    sql = ""
    start = index($0, "|Stmt=")
    if (start) sql = substr($0, start + 6)
    message = field("ErrorMessage")
    line = sprintf("%s QueryId=%s Db=%s StmtType=%s ErrorCode=%s ErrorMessage=%s Stmt=%s",
      field("Timestamp"), field("QueryId"), field("Db"), field("StmtType"), field("ErrorCode"),
      substr(message_text(message), 1, 500), substr(statement(sql), 1, 600))
    gsub(/\t/, " ", line)
    record = field("Timestamp") "\t" field("QueryId") "\t" (tolower(sql) ~ /^ *(select|show|desc)/) "\t" line
    if (message ~ /detailMessage = *$/) print record > empty
    else print record > other
    next
  }
  mode == "trace" {
    safe = substr(trace_line($0), 1, 400)
    if ($0 ~ /^(RuntimeLogger )?[0-9][0-9][0-9][0-9]-/) {
      planner = ""
      cause = ""
      if (match(safe, /\(mysql-nio-pool-[0-9]+\|[0-9]+\)/)) {
        thread = substr(safe, RSTART, RLENGTH)
        if (safe ~ /\[StmtExecutor.execute\(\):[0-9]+\]$/ && thread in prior)
          cause = prior[thread]
        delete prior[thread]
        if (safe ~ /\[StmtExecutor.executeByNereids\(\):[0-9]+\]$/ && index($0, "Nereids plan query failed")) {
          planner = thread
          frames = 0
        }
      }
    }
    if (planner && safe != "" && frames < 40) {
      prior[planner] = prior[planner] safe "\n"
      frames++
    }
    for (i = 1; i <= count; i++) {
      if (index($0, wanted[i])) {
        if (cause && !reported[i]) {
          block[i] = cause block[i]
          reported[i] = 1
        }
        left[i] = 61
      }
      if (left[i] > 0) {
        if (safe != "" && kept[i] < 120) {
          block[i] = block[i] safe "\n"
          kept[i]++
        }
        left[i]--
      }
    }
    cause = ""
    next
  }
  (safe = trace_line($0)) != "" { print substr(safe, 1, 400) }
  END {
    if (mode == "trace") for (i = 1; i <= count; i++) printf "=== %s\n%s", wanted[i], block[i]
  }
  '
}

zcat -f fe.audit.log* 2>/dev/null | filter audit

sort "$work/empty" | tail -20 >"$work/empty.latest"
sort "$work/other" | tail -40 >"$work/other.latest"

echo "failed statements in audit: $(cat "$work/empty" "$work/other" | wc -l | tr -d ' ')"
echo "failed with an empty message: $(wc -l <"$work/empty" | tr -d ' ')"
cut -f4 "$work/empty.latest"
echo "latest other failed statements:"
cut -f4 "$work/other.latest"

{
  sort -r "$work/empty.latest"
  sort -r "$work/other.latest" | awk -F '\t' '$3 == 1'
} | awk -F '\t' '$2 != "" && !seen[$2]++ { print $2 }' | head -10 >"$work/ids"

if [ -s "$work/ids" ]; then
  zcat -f fe.log* fe.warn.log* 2>/dev/null | filter trace
fi

if [ ! -s "$work/empty" ]; then
  echo "no empty message in audit; latest frontend exceptions:"
  {
    printf '%s\n' fe.warn.log.* | sort -V
    echo fe.warn.log
  } | while read -r log; do zcat -f "$log" 2>/dev/null; done | grep -A30 "Exception" | tail -80 | filter exceptions
fi
