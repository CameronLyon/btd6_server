"""Retired performance heuristics are never merged into training knowledge."""
RETIRED = frozenset({
    'type_eff', 'slot_eff', 'path_eff', 'build_eff', 'combo_eff', 'hero_eff',
    'open_rec', 'open_exact', 'open_dud', 'placement_bans', 'glue_rec', 'glue_base',
    'type_streak', 'type_last_game',
})
PRICES = {'place_cost', 'upg_cost'}


def clean(knowledge):
    return {key: value for key, value in knowledge.items() if key not in RETIRED}
