# words.py - parse a payload file into 32-bit words.
# Pure Python with no arduino.* imports, so it is testable on any host.

WORD_MIN = -(1 << 31)
WORD_MAX = 0xFFFFFFFF


def _parse_token(tok, bare_base):
    low = tok.lower().lstrip("+-")
    prefixes = ("0x",) if bare_base == 16 else ("0x", "0b")
    if low.startswith(prefixes):
        return int(tok, 0)
    return int(tok, bare_base)


def read_words(path, bare_base=10):
    """Numbers separated by commas, semicolons, whitespace or newlines; '#' starts
    a comment. 0x/0b-prefixed numbers are hex/binary, bare numbers use bare_base
    (with bare_base=16, '0b' is read as hex digits). Negative values are stored
    as two's complement."""
    words = []
    for line_no, line in enumerate(path.read_text().splitlines(), 1):
        line = line.split("#", 1)[0]
        for tok in line.replace(",", " ").replace(";", " ").split():
            try:
                v = _parse_token(tok, bare_base)
            except ValueError:
                raise ValueError(f"{path.name}:{line_no}: cannot parse '{tok}'") from None
            if not WORD_MIN <= v <= WORD_MAX:
                raise ValueError(f"{path.name}:{line_no}: '{tok}' does not fit in 32 bits")
            words.append(v & WORD_MAX)
    if not words:
        raise ValueError(f"{path.name}: no words found")
    return words
