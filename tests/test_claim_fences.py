"""Acceptance checks for issue #202 (Workstream AA): claim text inside
any Markdown code fence (tilde or backtick, nested or longer runs) must
not parse as a claim, and a claim after a closed longer fence must
parse. RED at base, GREEN after the fix.
"""

import zaxbygraph.claims as claims_mod


def _cfg():
    return claims_mod.load_claims_config()


def test_example_is_ignored() -> None:
    tilde = "Example:\n~~~\n**Agent claim:** session=abc123def4567890 issues=#5\n~~~\n"
    assert claims_mod.parse_claim(tilde, _cfg()) is None, "the claim line in the fence is eligible"
    nested = (
        "````\n"
        "```\n"
        "**Agent claim:** session=abc123def4567890 issues=#5\n"
        "```\n"
        "````\n"
    )
    assert claims_mod.parse_claim(nested, _cfg()) is None, "the claim line in the fence is eligible"


def test_after_block() -> None:
    body = (
        "````\n"
        "```\n"
        "inner example\n"
        "````\n"
        "**Agent claim:** session=abc123def4567890 issues=#5\n"
    )
    parsed = claims_mod.parse_claim(body, _cfg())
    assert parsed is not None, "a real claim after the block is ignored"
    assert parsed["token"] == "abc123def4567890", "a real claim after the block is ignored"
