import pytest

from chessmine.config import Account, load, parse_accounts, parse_tokens


def test_parse_accounts_sites_players_and_aliases():
    accounts = parse_accounts(
        "lichess:Carol@carol, chess.com:carol_cc@carol\ncc:friend ,li:other@pal"
    )
    assert accounts == [
        Account("lichess", "Carol", "carol"),
        Account("chesscom", "carol_cc", "carol"),
        Account("chesscom", "friend", "friend"),
        Account("lichess", "other", "pal"),
    ]


def test_parse_accounts_dedupes_case_insensitively():
    assert parse_accounts("lichess:Carol,lichess:carol") == [
        Account("lichess", "Carol", "Carol")
    ]


def test_parse_accounts_empty():
    assert parse_accounts("") == []
    assert parse_accounts(" , ,") == []


@pytest.mark.parametrize("bad", ["carol", "lichess:", "fics:carol"])
def test_parse_accounts_rejects_bad_entries(bad):
    with pytest.raises(ValueError):
        parse_accounts(bad)


def test_parse_tokens():
    assert parse_tokens("Carol:lip_aaa, other:lip_bbb") == {
        "carol": "lip_aaa",
        "other": "lip_bbb",
    }


def test_parse_tokens_error_does_not_leak_secret():
    with pytest.raises(ValueError) as exc:
        parse_tokens("lip_secretvalue")
    assert "lip_secretvalue" not in str(exc.value)


def test_token_lookup_falls_back_to_default():
    cfg = load(
        {
            "CHESS_ACCOUNTS": "lichess:a,lichess:b",
            "LICHESS_TOKENS": "A:lip_a",
            "LICHESS_TOKEN": "lip_default",
        }
    )
    assert cfg.lichess_token_for("a") == "lip_a"
    assert cfg.lichess_token_for("b") == "lip_default"


def test_token_lookup_none_without_tokens():
    assert load({}).lichess_token_for("a") is None
