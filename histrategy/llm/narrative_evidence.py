"""Localized projection of persisted narrative evidence."""
from __future__ import annotations


def render_evidence(evidence, ws, faction, territory, is_en):
    sections = []

    def add(title_en, title_zh, rows):
        if rows:
            sections.extend(["## " + (title_en if is_en else title_zh), *rows])

    def label(en, zh):
        return en if is_en else zh

    action_names = {"recruit": "征兵", "conscript": "强征", "disband": "遣散", "develop": "建设", "tax": "税率调整",
                    "attack": "进攻", "move": "调兵", "defend": "防守"}
    states = {"applied": "已执行", "rejected": "未执行", "unchanged": "数值未变"}
    reasons = {"invalid_unit_type": "兵种无效", "invalid_territory": "城池无效", "not_owned": "非己方领地",
               "insufficient_treasury": "府库不足", "below_minimum_or_budget": "低于最低执行量或超出预算",
               "inconsistent_deployed_strength": "军队台账不一致", "invalid_state": "状态无效",
               "invalid_source": "出发地不属己方",
               "no_army_at_source": "出发地没有可用部队", "insufficient_troops": "指定兵力不足",
               "invalid_amount": "调兵数量无效", "invalid_command": "命令校验失败"}
    commands = []
    for entry in evidence.get("commands", []):
        action = entry["action"]
        status = entry["status"]
        text = f"{faction(entry['faction'])}: {label(action, action_names.get(action, action))}"
        if entry.get("territory"):
            text += f" @ {territory(entry['territory'])}"
        text += f" — {label(status, states.get(status, status))}"
        if "requested" in entry:
            text += f"; {label('requested', '请求')} {entry['requested']:,}"
        if "amount" in entry:
            text += f"; {label('actual', '实际')} {entry['amount']:,}"
        if "before" in entry:
            if action == "tax":
                text += f"; {entry['before']:.1%} → {entry['after']:.1%}"
            else:
                text += f"; {entry['before']:g} → {entry['after']:g}"
        if entry.get("treasury_delta"):
            text += f"; {label('treasury', '府库')} {entry['treasury_delta']:+g}"
        if entry.get("reason"):
            reason = entry["reason"]
            text += f"; {label(reason, reasons.get(reason, reason))}"
        commands.append("- " + text)
    negotiation_labels = {"alliance_formed": "结盟获准", "alliance_broken": "解除盟约", "alliance_rejected": "结盟遭拒"}
    for event in evidence.get("negotiations", []):
        kind = event["type"]
        commands.append(f"- {faction(event['source'])} → {faction(event['target'])}: "
                        f"{label(kind, negotiation_labels.get(kind, kind))}")
    add("Recorded order outcomes (during execution)", "政令执行实录（执行阶段）", commands)

    def relation(row):
        old = label("allied", "结盟") if row["allied_before"] else label("not allied", "未结盟")
        new = label("allied", "结盟") if row["allied_after"] else label("not allied", "未结盟")
        return (f"- {faction(row['faction'])} → {faction(row['target'])}: "
                f"{old} → {new}; {label('relation', '关系值')} {row['before']} → {row['after']}")

    add("Diplomatic changes", "外交变局", [relation(r) for r in evidence.get("diplomacy", [])])
    crisis_names = {"food_depleted": "粮草耗尽", "treasury_depleted": "府库耗尽", "strength_depleted": "兵力耗尽",
                    "critical_morale": "士气跌入危机阈值", "eliminated": "势力灭亡",
                    "last_territory_lost": "失去最后一座城池", "famine": "发生饥荒"}
    add("Critical events", "关键危机", [
        f"- {faction(r['faction'])}: {label(r['kind'], crisis_names.get(r['kind'], r['kind']))}"
        + (f" ({r['value']})" if "value" in r else "") for r in evidence.get("crises", [])
    ])
    warnings = []
    for row in evidence.get("warnings", []):
        kind = row["kind"]
        if kind == "low_food":
            detail = label("falling grain reserves", "粮草告警：存粮下降")
        elif kind == "low_treasury":
            detail = label("falling fiscal reserves", "财政告警：府库下降")
        elif kind == "low_morale":
            detail = label("low morale", "士气告警") + f" {row['value']}/100"
        else:
            detail = label("unpaid recurring expenses", "经常性开支欠付") + f" {row['value']:,}"
        if "stock" in row:
            detail += label(f" ({row['stock']:,} vs this season's demand {row['demand']:,})",
                            f"（余量 {row['stock']:,}，本季需求 {row['demand']:,}）")
        warnings.append(f"- {faction(row['faction'])}: {detail}")
    add("Faction risk alerts (observed, not forecasts)", "各势力风险预警（实测，非预测）", warnings)
    policies = []
    for r in evidence.get("policies", []):
        if r["kind"] == "tax_rate":
            policies.append(f"- {faction(r['faction'])}: {label('tax rate', '税率')} "
                            f"{r['before']:.1%} → {r['after']:.1%}")
        elif r["kind"] == "development":
            policies.append(f"- {territory(r['territory'])}: {label('development', '发展度')} "
                            f"{r['before']:g} → {r['after']:g}")
    add("Final domestic changes", "最终内政变化", policies)
    penalty_names = {"欠饷逃兵": "unpaid troops deserted", "裁军转为预备役": "troops transferred to reserves",
                     "缺粮减员": "food shortage losses", "士气溃散": "morale collapse"}
    penalty_rows = []
    for r in evidence.get("penalties", []):
        losses = "; ".join(
            f"{label(penalty_names.get(loss['reason'], loss['reason']), loss['reason'])}: -{loss['amount']:,}"
            for loss in r["losses"]
        )
        penalty_rows.append(f"- {faction(r['faction'])}: {losses}")
    add("Recorded fiscal and food penalties", "财政与粮食惩罚实录", penalty_rows)
    weather = {"drought": "旱灾", "flood": "洪灾", "pestilence": "疫病", "bumper_harvest": "丰收", "cold_wave": "寒潮"}
    disaster = evidence.get("major_disaster")
    if disaster:
        locations = ", ".join(territory(tid) for tid in disaster["territories"])
        more = disaster["territory_count"] - len(disaster["territories"])
        if more:
            locations += label(f" and {more} other territories", f"等{disaster['territory_count']}处")
        add("Major disaster", "重大灾情", [
            f"- {faction(disaster['faction'])} · {locations}: {label(disaster['event'], weather[disaster['event']])}"
        ])
    history = []
    for r in evidence.get("continuity", []):
        facts = [f"{territory(c['territory'])}: {faction(c['defender'])} → {faction(c['attacker'])}"
                 for c in r.get("captures", [])]
        facts.extend(relation(d).removeprefix("- ") for d in r.get("diplomacy", []))
        if facts:
            history.append(f"- {label('Quarter', '回合')} {r['quarter']}: " + "; ".join(facts))
    add("Previous settled events (not current-quarter events)", "前情提要（往季已结算事实）", history)
    return sections
