"""Compatibility helpers for Cargo's TOML 1.1 manifest syntax."""

import tomllib


def parse(text):
    """Parse TOML 1.1 multiline inline tables with Python's TOML 1.0 parser."""
    output = []
    braces = 0
    quote = None
    triple = False
    escaped = False
    comment = False
    index = 0
    while index < len(text):
        char = text[index]
        if comment:
            if char in "\r\n":
                comment = False
                output.append(" " if braces else char)
            else:
                output.append(" ")
            index += 1
            continue
        if quote is not None:
            if triple:
                if text.startswith(quote * 3, index):
                    output.extend(quote * 3)
                    index += 3
                    quote = None
                    triple = False
                    continue
                output.append(char)
                index += 1
                continue
            output.append(char)
            if escaped:
                escaped = False
            elif char == "\\" and quote == '"':
                escaped = True
            elif char == quote:
                quote = None
            index += 1
            continue
        if char == "#":
            comment = True
            output.append(" ")
        elif char in "\"'":
            quote = char
            triple = text.startswith(char * 3, index)
            count = 3 if triple else 1
            output.extend(char * count)
            index += count
            continue
        elif char == "{":
            braces += 1
            output.append(char)
        elif char == "}":
            while output and output[-1].isspace():
                output.pop()
            if output and output[-1] == ",":
                output.pop()
            braces = max(0, braces - 1)
            output.append(char)
        elif char in "\r\n" and braces:
            output.append(" ")
        else:
            output.append(char)
        index += 1
    return tomllib.loads("".join(output))
