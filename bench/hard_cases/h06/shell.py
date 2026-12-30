"""Split a shell command line into simple commands."""
import re
import shlex

SEPARATORS = re.compile(r"&&|\|\||;")


def simple_commands(line):
    for part in SEPARATORS.split(line):
        words = shlex.split(part)
        while words and re.fullmatch(r"[A-Za-z_]\w*=.*", words[0]):
            words = words[1:]
        if words:
            yield words
