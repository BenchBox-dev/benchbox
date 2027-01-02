import re


def listed_options(help_text: str) -> set[str]:
    return set(re.findall(r"^ {2}(?:-\w(?: [A-Z_]+)?, )?(--[\w-]+)", help_text, re.MULTILINE))


def listed_commands(help_text: str) -> set[str]:
    return set(re.findall(r"^ {2}([\w-]+)", help_text.partition("\nCommands:\n")[2], re.MULTILINE))
