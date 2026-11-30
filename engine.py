import json
import math
import os
import random
import time
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .models import BUILDINGS, EXPEDITIONS, TECH_TREE, Empire, Expedition, ResearchTask


def fmt_num(n: float) -> str:
    if n < 1000:
        return f"{n:.1f}" if n % 1 else f"{int(n)}"
    suffixes = ["", "K", "M", "B", "T", "Qa", "Qi"]
    idx = min(int(math.floor(math.log10(abs(n)) / 3)), len(suffixes) - 1)
    return f"{n / (1000 ** idx):.2f}{suffixes[idx]}"


def fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}h {m}m"
    if m:
        return f"{m}m {s}s"
    return f"{s}s"


AI_PRESETS = [
    ("ai_solaris", "Solaris Syndicate", "merchant"),
    ("ai_krell", "Krell Armada", "warlord"),
    ("ai_aegis", "Aegis Collective", "turtle"),
]


class IdleEmpireEngine:
    def __init__(self, state_path: str = "empire_idle_state.json"):
        self.state_path = Path(state_path)
        self.empires: Dict[str, Empire] = {}
        self.max_offline_seconds = 86400
        self.load()
        self._seed_ai_factions()

    def _seed_ai_factions(self) -> None:
        for key, name, personality in AI_PRESETS:
            if key not in self.empires:
                self.empires[key] = Empire(
                    owner=key,
                    name=name,
                    is_ai=True,
                    ai_personality=personality,
                    credits=500.0,
                    ore=300.0,
                    energy=150.0,
                    ships=15.0,
                )

    def load(self) -> None:
        if not self.state_path.exists():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            for key, data in raw.get("empires", {}).items():
                exp_data = data.pop("active_expedition", None)
                res_data = data.pop("active_research", None)
                emp = Empire(**data)
                if exp_data:
                    emp.active_expedition = Expedition(**exp_data)
                if res_data:
                    emp.active_research = ResearchTask(**res_data)
                self.empires[key] = emp
        except Exception as exc:
            print(f"[ENGINE] State load error: {exc}")

    def save(self) -> None:
        payload = {"saved_at": time.time(), "empires": {}}
        for key, emp in self.empires.items():
            payload["empires"][key] = asdict(emp)
        tmp = self.state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        os.replace(tmp, self.state_path)

    def sync_empire(self, key: str) -> List[str]:
        emp = self.empires.get(key.lower())
        if not emp:
            return []

        now = time.time()
        elapsed = max(0.0, now - emp.last_tick)
        if elapsed < 1.0:
            return []

        capped = min(elapsed, self.max_offline_seconds)
        active_sec = min(capped, 60.0)
        idle_sec = max(0.0, capped - 60.0)
        eff = emp.offline_efficiency()
        effective_sec = active_sec + (idle_sec * eff)

        rates = emp.production_rates()
        cap = emp.storage_cap()

        emp.credits = min(cap, emp.credits + rates["credits"] * effective_sec)
        emp.ore = min(cap, emp.ore + rates["ore"] * effective_sec)
        emp.energy = min(cap, emp.energy + rates["energy"] * effective_sec)
        emp.ships = min(cap / 10.0, emp.ships + rates["ships"] * effective_sec)
        emp.last_tick = now

        notes: List[str] = []

        # Resolve completed offline research
        if emp.active_research and now >= emp.active_research.end_time:
            rt = emp.active_research
            emp.active_research = None
            emp.techs[rt.tech_key] = rt.target_lvl
            tech_name = TECH_TREE[rt.tech_key]["name"]
            notes.append(f"[Research Complete] {tech_name} reached Lv.{rt.target_lvl}!")

        # Resolve completed expedition
        if emp.active_expedition and now >= emp.active_expedition.end_time:
            notes.append(self._resolve_expedition(emp))

        return notes

    def _resolve_expedition(self, emp: Empire) -> str:
        exp = emp.active_expedition
        emp.active_expedition = None
        if not exp:
            return ""
        spec = EXPEDITIONS[exp.kind]
        survived = sum(1 for _ in range(exp.ships_sent) if random.random() > spec["risk"])
        cap = emp.storage_cap()
        cr_loot = survived * 45.0 * spec["reward_mult"] * emp.prestige_multiplier()
        ore_loot = cr_loot * 0.6
        emp.ships = min(cap / 10.0, emp.ships + survived)
        emp.credits = min(cap, emp.credits + cr_loot)
        emp.ore = min(cap, emp.ore + ore_loot)
        return (
            f"[Expedition Complete] {survived}/{exp.ships_sent} ships returned from "
            f"{spec['label']} (+{fmt_num(cr_loot)} Credits, +{fmt_num(ore_loot)} Ore)."
        )

    def resolve_combat(self, attacker: Empire, defender: Empire) -> str:
        atk_ships = int(attacker.ships)
        def_ships = int(defender.ships)
        atk_power = atk_ships * random.uniform(0.85, 1.25) * attacker.combat_multiplier()
        def_power = (def_ships + 5) * random.uniform(0.85, 1.25) * defender.combat_multiplier()

        if atk_power > def_power:
            stolen_cr = defender.credits * 0.15
            stolen_ore = defender.ore * 0.15
            atk_loss = max(1, int(atk_ships * 0.10))
            def_loss = int(def_ships * 0.25)

            attacker.ships = max(0, attacker.ships - atk_loss)
            defender.ships = max(0, defender.ships - def_loss)
            defender.credits -= stolen_cr
            defender.ore -= stolen_ore

            cap = attacker.storage_cap()
            attacker.credits = min(cap, attacker.credits + stolen_cr)
            attacker.ore = min(cap, attacker.ore + stolen_ore)
            return (
                f"[VICTORY] {attacker.name} raided {defender.name}! Plundered "
                f"{fmt_num(stolen_cr)} Cr & {fmt_num(stolen_ore)} Ore "
                f"(Lost {atk_loss} ships; Defender lost {def_loss})."
            )
        else:
            atk_loss = max(1, int(atk_ships * 0.30))
            attacker.ships = max(0, attacker.ships - atk_loss)
            return (
                f"[DEFEAT] {defender.name} repelled {attacker.name}'s fleet! "
                f"Attacker lost {atk_loss} ships."
            )

    def step_ai_factions(self) -> Optional[str]:
        """Background AI tick: AI factions upgrade buildings, queue tech, and occasionally raid."""
        ai_keys = [k for k, e in self.empires.items() if e.is_ai]
        human_keys = [k for k, e in self.empires.items() if not e.is_ai]
        if not ai_keys:
            return None

        actor_key = random.choice(ai_keys)
        self.sync_empire(actor_key)
        ai = self.empires[actor_key]

        # 1. AI Building prioritization by personality
        priorities = {
            "merchant": ["tradehub", "silo", "mine", "reactor", "shipyard"],
            "warlord": ["shipyard", "mine", "reactor", "tradehub", "silo"],
            "turtle": ["silo", "reactor", "mine", "tradehub", "shipyard"],
        }.get(ai.ai_personality, list(BUILDINGS.keys()))

        for b_key in priorities:
            qty = ai.max_affordable(b_key)
            if qty >= 1:
                buy_qty = min(qty, 3)
                cost = ai.building_cost(b_key, buy_qty)
                res = BUILDINGS[b_key]["cost_res"]
                setattr(ai, res, getattr(ai, res) - cost)
                ai.buildings[b_key] = ai.buildings.get(b_key, 0) + buy_qty
                break

        # 2. AI Tech Research
        if not ai.active_research:
            for t_key, spec in TECH_TREE.items():
                lvl = ai.techs.get(t_key, 0)
                if lvl >= spec["max_lvl"]:
                    continue
                req = spec["req"]
                if req and ai.techs.get(req, 0) < 1:
                    continue
                cost, dur = ai.tech_cost_and_time(t_key)
                if ai.energy >= cost:
                    ai.energy -= cost
                    now = time.time()
                    ai.active_research = ResearchTask(
                        tech_key=t_key, target_lvl=lvl + 1, start_time=now, end_time=now + dur
                    )
                    break

        # 3. Warlord AI occasionally raids a random player
        if ai.ai_personality == "warlord" and human_keys and ai.ships >= 20 and random.random() < 0.25:
            target_key = random.choice(human_keys)
            self.sync_empire(target_key)
            target = self.empires[target_key]
            if target.credits > 300:
                report = self.resolve_combat(ai, target)
                return f"[AI ALERT] {report}"

        return None





