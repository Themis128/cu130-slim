from app.services._agentfix_battle import battle_score


def test_battle_score():
    assert battle_score(2) == 44
