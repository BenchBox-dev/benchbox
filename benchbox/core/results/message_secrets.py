from __future__ import annotations

import re

from benchbox.core.results.platform_options import REDACTED_VALUE

_SECRET_WORD = (
    r"secret|passw(?:or)?d|pass_?phrase|passcode|pwd|credential|delegation|keytab|authori[sz]ation|bearer|"
    r"connection[_ ]?string|shared[_ ]?access[_ ]?signature|key_?id(?![a-z])|encryptkey|(?<![a-z])(?:pat|dsn|jwt|sas)(?![a-z])|"
    r"(?:access|account|api|auth|client|encryption|kms|master|private|shared|signing|ssh|symmetric)[_. -]?key|"
    r"(?:_|auth|access|session)token"
)
_STORAGE_OR_SERVER_FUNCTION = (
    r"(?:(?<![a-z0-9])|(?<=\\[nrt]))"
    r"(?:s3|gcs|oss|cosn|iceberg|paimon|delta_?lake|datalake|hudi|azure|hdfs|remote|mysql|postgresql|mongo|"
    r"redis(?!t)|rabbitmq|jdbc|arrowflight|(?:add_)?parquet_key)"
    r"(?!\w{0,30}(?:error|exception|warning)\s{0,99}\()\w{0,30}\s{0,99}\((?!\d+\.\d|\w+\))"
)
_QUOTE = r"(?:['\"`\u2018\u2019\u201c\u201d]|\$\w{0,63}\$|&#39;|&quot;|\\u0027|\\u0022)"
_TOKEN_OPTION = (
    r"(?<!expected )(?<!illegal )(?<!unrecognized )(?<!mismatched )(?<!next )"
    r"(?<!last )(?<!got )"
    rf"token(?:\\*{_QUOTE})?\s{{0,99}}(?:(?:=>|:=|[=:,(]|\bto\b)\s{{0,99}})?\\*{_QUOTE}"
)
_MENTIONS_SECRET_RE = re.compile(
    rf"{_SECRET_WORD}|{_STORAGE_OR_SERVER_FUNCTION}|\bidentified\b|\\[nrt]identified\b|(?-i:TOKEN\b)|"
    rf"\btoken\s{{0,99}}=|{_TOKEN_OPTION}|\bsalt\b|\bsse[\w.-]{{0,30}}key|{_QUOTE}[as]k\\*{_QUOTE}",
    flags=re.IGNORECASE,
)
_FROM_FIRST_QUOTE_RE = re.compile(rf"(?<!\\)\\*{_QUOTE}.*", flags=re.DOTALL)
_AUTHORIZATION_HEADER_RE = re.compile(
    r"(authori[sz]ation[\w-]{0,99}\s{0,99}(?:=>|:=|=|:)\s{0,99})(?!bearer\s)\S[^\r\n]*", flags=re.IGNORECASE
)
_UNQUOTED_SECRET_RE = re.compile(
    rf"((?:{_SECRET_WORD}|\btoken)[\w.-]{{0,99}}\s{{0,99}}(?:=>|:=|==?)\s{{0,99}})"
    r"(?:(?:bearer|basic|digest|negotiate)\s{1,99})?\S+",
    flags=re.IGNORECASE,
)
_SYNTAX_ERROR_RE = re.compile(
    r"syntax|unexpected(?! (?:keyword|error|value))|mismatched|extraneous|unclosed|unterminated|unrecognized token|"
    r"tokenizing|no viable alternative|\bpars(?:e|er|ing)\b|parse(?:r?error|exception)|\bnear\b|at position \d|"
    r"LINE \d+:|Line \d+, Col: \d|\bexpecting \S+ line \d|\bexpected: .{1,99}, found: |== SQL ==|--> SQL:",
    flags=re.IGNORECASE,
)
_PARSER_TOKEN_TEXT_RE = re.compile(
    r"(<Token token_type: [^,]{1,99}, text: ).*?(?=, line: \d{1,9}, col: \d|\Z)", flags=re.DOTALL
)
_APOSTROPHE_RE = re.compile(r"(?<=n)'(?=t\b)")
_NUMBER_OR_DATE_RE = re.compile(r"(?<![\w'])'(?:[\d.]{1,4}|\d{4}-\d\d-\d\d[\d:. ]{0,16})'(?![\w'])")
_SQL_EXCERPT_RE = re.compile(
    r"(?:position \d{1,9} \(|LINE \d{1,9}:(?!\d)|Line \d{1,9}, Col: \d{1,9}\.?|string literal|, found:|unrecognized token:|"
    r"tokenizing|token (?=\[')|== SQL ==|--> SQL:)\s{0,99}",
    flags=re.IGNORECASE,
)
_NOTHING_OR_ONE_WORD_QUOTED_RE = re.compile(
    r"[^'\"`\u2018\u2019\u201c\u201d$&\\]*(?:(?P<quote>['\"`])(?P<word>[^\s'\"`$&\\]*)(?P=quote)(?![^\s.,:;)\]])"
    r"[^'\"`\u2018\u2019\u201c\u201d$&\\]*)?"
)


def _quotes_more_than_one_word(text: str) -> bool:
    text, numbers = _NUMBER_OR_DATE_RE.subn("", _APOSTROPHE_RE.sub("", text))
    rest = _NOTHING_OR_ONE_WORD_QUOTED_RE.fullmatch(text)
    return rest is None or bool(numbers and rest["word"])


def _redact_from_quote_or_excerpt(text: str) -> str:
    quote = _FROM_FIRST_QUOTE_RE.search(text)
    if quote is None:
        return text
    excerpt = _SQL_EXCERPT_RE.search(text)
    start = min(quote.start(), excerpt.end()) if excerpt else quote.start()
    return text[:start] + REDACTED_VALUE


def _redact_syntax_error(text: str) -> str:
    excerpt = _SQL_EXCERPT_RE.search(text)
    if excerpt and not _quotes_more_than_one_word(text[: excerpt.start()]):
        shown_sql = _NUMBER_OR_DATE_RE.sub("", _APOSTROPHE_RE.sub("", text[excerpt.end() :]))
        return text[: excerpt.end()] + REDACTED_VALUE if _FROM_FIRST_QUOTE_RE.search(shown_sql) else text
    return _redact_from_quote_or_excerpt(text) if _quotes_more_than_one_word(text) else text


def redact_quoted_secrets(text: str) -> str:
    text = _PARSER_TOKEN_TEXT_RE.sub(rf"\g<1>{REDACTED_VALUE}", text)
    text = _AUTHORIZATION_HEADER_RE.sub(rf"\g<1>{REDACTED_VALUE}", text)
    if _MENTIONS_SECRET_RE.search(text):
        text = _redact_from_quote_or_excerpt(text)
    elif _SYNTAX_ERROR_RE.search(text):
        text = _redact_syntax_error(text)
    return _UNQUOTED_SECRET_RE.sub(rf"\g<1>{REDACTED_VALUE}", text)
