"""Localized strategic suggestions based on the current faction state."""

from __future__ import annotations

_GENERIC_SUGGESTIONS = {
    "zh": {
        "low_food": "粮草不足，宜发展农业、推行屯田",
        "low_treasury": "资金短缺，宜降低开支、发展商业",
        "low_morale": "民心不稳，宜减轻赋税、安抚百姓",
        "low_strength": "兵力薄弱，宜招募新兵、训练士卒",
        "small_territory": "领地狭小，宜伺机扩张",
        "defaults": [
            "整顿内政，发展农业，储备粮草",
            "操练兵马，修缮城防",
            "遣使与邻近势力商议通商",
            "减轻赋役，安抚百姓",
        ],
    },
    "en": {
        "low_food": "Low food — develop agriculture, establish supply lines",
        "low_treasury": "Low treasury — cut spending, develop trade",
        "low_morale": "Low morale — reduce taxes, appease the people",
        "low_strength": "Low troops — recruit soldiers, train forces",
        "small_territory": "Small territory — seek expansion opportunities",
        "defaults": [
            "Develop agriculture and build grain reserves",
            "Train troops and repair defenses",
            "Send envoys to negotiate trade with neighboring factions",
            "Reduce taxes to improve public morale",
        ],
    },
}


def build_suggestions(ws, faction_id: str, lang: str = "zh", *, limit: int = 3) -> list[str]:
    """Prioritize advice about shortages, then fill with general actions."""
    i18n = _GENERIC_SUGGESTIONS.get(lang, _GENERIC_SUGGESTIONS["zh"])
    faction = ws.factions.get(faction_id) if ws else None
    suggestions = []

    if faction:
        checks = [
            ("low_food", lambda f: (getattr(f, "food", 0) or 0) < 5000),
            ("low_treasury", lambda f: (getattr(f, "treasury", 0) or 0) < 5000),
            ("low_morale", lambda f: (getattr(f, "morale_actual", 50) or 50) < 40),
            ("low_strength", lambda f: (getattr(f, "strength_actual", 0) or 0) < 5000),
        ]
        for key, check in checks:
            if check(faction):
                suggestions.append(i18n[key])

        territories = len(getattr(faction, "territories", []) or [])
        if territories <= 1:
            suggestions.append(i18n["small_territory"])

    suggestions.extend(i18n["defaults"])
    return suggestions[:limit]
