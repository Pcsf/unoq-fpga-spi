import pathlib

import pytest

from words import read_count, read_words, write_result

DATA_CSV = pathlib.Path(__file__).parent.parent / "app" / "python" / "data.csv"


def words_from(tmp_path, text, **kw):
    p = tmp_path / "payload.csv"
    p.write_text(text)
    return read_words(p, **kw)


def test_decimal(tmp_path):
    assert words_from(tmp_path, "0 1 4294967295") == [0, 1, 0xFFFFFFFF]


def test_hex(tmp_path):
    assert words_from(tmp_path, "0xDEADBEEF 0X10 0xffffffff") == [0xDEADBEEF, 0x10, 0xFFFFFFFF]


def test_binary(tmp_path):
    assert words_from(tmp_path, "0b101 0B1") == [5, 1]


def test_negative_is_twos_complement(tmp_path):
    assert words_from(tmp_path, "-1 -2147483648 -0x1 -0b10") == [
        0xFFFFFFFF, 0x80000000, 0xFFFFFFFF, 0xFFFFFFFE]


def test_bare_hex_with_base_16(tmp_path):
    assert words_from(tmp_path, "DEADBEEF 10 0x10", bare_base=16) == [0xDEADBEEF, 0x10, 0x10]


def test_base_16_reads_0b_as_hex_digits(tmp_path):
    # In a bare-hex file "0B1F" is the hex word 0x0B1F, not a binary literal.
    assert words_from(tmp_path, "0B1F 0b10", bare_base=16) == [0x0B1F, 0x0B10]


def test_leading_zeros_in_decimal(tmp_path):
    assert words_from(tmp_path, "0010 -007") == [10, 0xFFFFFFF9]


def test_comments_and_blank_lines(tmp_path):
    text = "# header\n\n1 # trailing comment 2\n   \n#3\n4\n"
    assert words_from(tmp_path, text) == [1, 4]


def test_mixed_separators(tmp_path):
    assert words_from(tmp_path, "1,2;3 4\t5\n6,,7 ;; 8") == [1, 2, 3, 4, 5, 6, 7, 8]


def test_crlf_line_endings(tmp_path):
    assert words_from(tmp_path, "1,2\r\n3\r\n") == [1, 2, 3]


@pytest.mark.parametrize("tok", ["4294967296", "0x100000000", "-2147483649", "-0x80000001"])
def test_out_of_range(tmp_path, tok):
    with pytest.raises(ValueError, match=rf"payload\.csv:2: '{tok}' does not fit in 32 bits"):
        words_from(tmp_path, f"1\n{tok}\n")


@pytest.mark.parametrize("tok", ["12abc", "0xG1", "0b102", "abc", "1.5"])
def test_garbage_token(tmp_path, tok):
    with pytest.raises(ValueError, match=rf"payload\.csv:3: cannot parse '{tok}'"):
        words_from(tmp_path, f"1\n2\n3 {tok}\n")


def test_garbage_names_bare_hex_in_base_10(tmp_path):
    with pytest.raises(ValueError, match=r"cannot parse 'DEADBEEF'"):
        words_from(tmp_path, "DEADBEEF")


@pytest.mark.parametrize("text", ["", "\n\n", "# only a comment\n"])
def test_empty_file(tmp_path, text):
    with pytest.raises(ValueError, match=r"payload\.csv: no words found"):
        words_from(tmp_path, text)


def test_example_payload():
    words = read_words(DATA_CSV)
    assert len(words) == 18
    assert words[0] == 0xDEADBEEF
    assert words[1] == 1  # frame counter start
    assert 0xFFFFFFFF in words and 0x80000000 in words


def test_count_is_the_default_without_a_file(tmp_path):
    assert read_count(tmp_path / "count.txt", 100) == 100


def test_count_file_is_used_for_one_run_only(tmp_path):
    p = tmp_path / "count.txt"
    p.write_text("250\n")
    assert read_count(p, 100) == 250
    assert read_count(p, 100) == 100


def test_empty_count_file_asks_for_the_default(tmp_path):
    p = tmp_path / "count.txt"
    p.write_text("\n")
    assert read_count(p, 100) == 100
    assert not p.exists()


@pytest.mark.parametrize("text", ["0", "-5", "many", "1.5"])
def test_bad_count_is_an_error_and_is_not_kept(tmp_path, text):
    p = tmp_path / "count.txt"
    p.write_text(text)
    with pytest.raises(ValueError, match=r"count\.txt: burst count must be a positive integer"):
        read_count(p, 100)
    assert not p.exists()


def test_result_file_holds_the_report_of_the_last_run(tmp_path):
    p = tmp_path / "result.txt"
    write_result(p, "Sent: 100 bursts")
    write_result(p, "ERROR: stream stopped at 40 of 100 bursts")
    assert p.read_text() == "ERROR: stream stopped at 40 of 100 bursts\n"
    assert list(tmp_path.iterdir()) == [p]
