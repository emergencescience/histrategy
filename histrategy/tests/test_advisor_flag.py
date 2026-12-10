"""The council contract now determines options solely from the player goal."""
from histrategy.server.advisor_service import council_query


def test_council_prompt_does_not_override_schema():
    for lang in ("zh", "en"):
        assert "test goal" in council_query(lang, "test goal")
        assert "Decree:" not in council_query(lang, "")
        assert "策令：" not in council_query(lang, "")
