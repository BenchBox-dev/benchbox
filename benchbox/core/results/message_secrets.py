from __future__ import annotations

import re

from benchbox.core.results.platform_options import REDACTED_VALUE

_SECRET_WORD = (
    r"secret|passw(?:or)?d|pass_?phrase|passcode|pwd|credential|delegation|keytab|authori[sz]ation|bearer|"
    r"connection[_ ]?string|shared[_ ]?access[_ ]?signature|key_?id(?![a-z])|encryptkey|\b(?:pat|dsn|jwt)\b|"
    r"(?:access|account|api|auth|client|encryption|kms|master|private|shared|signing|ssh|symmetric)[_. -]?key|"
    r"(?:_|auth|access|session)token"
)
_STORAGE_OR_SERVER_FUNCTION = (
    r"(?:(?<![a-z0-9])|(?<=\\[nrt]))"
    r"(?:s3|gcs|oss|cosn|iceberg|paimon|delta_?lake|datalake|hudi|azure|hdfs|remote|mysql|postgresql|mongo|"
    r"redis(?!t)|rabbitmq|jdbc|arrowflight|(?:add_)?parquet_key)\w{0,30}\s{0,99}\((?!\d+\.\d|\w+\))"
)
_QUOTE = r"(?:['\"`\u2018\u2019\u201c\u201d]|\$\w{0,63}\$|&#39;|&quot;|\\u0027|\\u0022)"
_TOKEN_OPTION = (
    r"(?<!expected )(?<!invalid )(?<!unknown )(?<!illegal )(?<!unrecognized )(?<!mismatched )(?<!next )"
    r"(?<!last )(?<!got )"
    rf"token(?:\\*{_QUOTE})?\s{{0,99}}(?:=>|:=|[=:,(]|\bto\b)?\s{{0,99}}\\*{_QUOTE}"
)
_MENTIONS_SECRET_RE = re.compile(
    rf"{_SECRET_WORD}|{_STORAGE_OR_SERVER_FUNCTION}|\bidentified\b|\\[nrt]identified\b|(?-i:TOKEN\b)|"
    rf"\btoken\s{{0,99}}=|{_TOKEN_OPTION}|\bsas\b|\bsalt\b|\bsse[\w.-]{{0,30}}key|{_QUOTE}[as]k\\*{_QUOTE}",
    flags=re.IGNORECASE,
)
_FROM_FIRST_QUOTE_RE = re.compile(rf"(?<!\\)\\*{_QUOTE}.*", flags=re.DOTALL)
_NUMBER_OR_DATE = r"(?:[\d.]{1,4}|\d{4}-\d\d-\d\d[\d:. ]{0,16})"
_UNQUOTED_SECRET_RE = re.compile(
    rf"((?:{_SECRET_WORD}|\btoken|\bsas)[\w.-]{{0,99}}\s{{0,99}}(?:=>|:=|==?)\s{{0,99}})\S+", flags=re.IGNORECASE
)
_POINTS_AT_TEXT_VALUE_RE = re.compile(
    rf"((?:\bposition \d{{1,9}} \(|{_QUOTE})\\*(?:'|&#39;|\\u0027)|\bstring literal\s{{1,9}}\\*{_QUOTE})"
    rf"(?![\s,;.)\]]|\Z|(?<=\"')[^'\"\\]{{0,99}}' [a-z]|(?:\\*{_QUOTE}){{0,3}}{_NUMBER_OR_DATE}\\*{_QUOTE}).*",
    flags=re.IGNORECASE | re.DOTALL,
)
_EXCERPT_AFTER_KEYWORD_RE = re.compile(
    rf"((?:\bfailed at position \d{{1,9}} \(|\bsyntax to use near ')[^'\"]{{0,999}}?)(?<!\\)\\*(?!' at line){_QUOTE}.*",
    flags=re.IGNORECASE | re.DOTALL,
)
_CUT_OFF_EXCERPT_RE = re.compile(rf"((?:\b|(?<=\\n))LINE \d{{1,9}}: \.\.\.)[^\n]{{0,999}}?{_QUOTE}.*", flags=re.DOTALL)


def redact_quoted_secrets(text: str) -> str:
    if _MENTIONS_SECRET_RE.search(text):
        text = _FROM_FIRST_QUOTE_RE.sub(REDACTED_VALUE, text)
    text = _POINTS_AT_TEXT_VALUE_RE.sub(rf"\g<1>{REDACTED_VALUE}", text)
    text = _EXCERPT_AFTER_KEYWORD_RE.sub(rf"\g<1>{REDACTED_VALUE}", text)
    text = _CUT_OFF_EXCERPT_RE.sub(rf"\g<1>{REDACTED_VALUE}", text)
    return _UNQUOTED_SECRET_RE.sub(rf"\g<1>{REDACTED_VALUE}", text)
