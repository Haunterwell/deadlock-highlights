"""Le um replay (.dem) com o boon-deadlock e acha os multi-kills."""
import math
from pathlib import Path

STEAM64_BASE = 76561197960265728

# momentos especiais que o usuario pode ligar: chave (igual na config) -> nome mostrado
MOMENTS = {
    "first_kill": "1º abate",
    "first_guardian": "1º Guardian",
    "first_walker": "1º Walker",
    "patron": "Patrono",
}
PATRON_FINAL_PHASE = 1  # boon.patron_phase_names(): 0 normal, 2 transformando, 1 final
HIT_WINDOW_S = 15  # ate quantos segundos antes da queda procurar quem bateu no objetivo


# camera parada olhando o objetivo (unidades do jogo)
CAM_DISTS = (1000, 850, 700, 550)  # da mais afastada para a mais perto, se a de longe nao tiver espaco livre
CAM_HEIGHT = 350                   # acima da base do objetivo
CAM_AIM = 150                      # ponto do objetivo que fica no centro da imagem
CAM_BEARINGS = 24


def objective_camera(demo, team, pos):
    """[x, y, z, pitch, yaw] de uma camera afastada olhando para `pos`.

    O replay nao traz as paredes do mapa; o que ele traz e por onde os jogadores andaram. Uma linha reta
    com jogadores passando nela inteira e espaco aberto, entao a camera vai para a ponta da melhor linha.
    """
    import polars as pl

    x, y, z = pos
    enemy = math.pi / 2 if team == 2 else -math.pi / 2  # de onde o time inimigo chega
    far = CAM_DISTS[0] + 200
    near = demo.player_ticks.filter(
        pl.col("is_alive") & ((pl.col("x") - x).abs() < far) & ((pl.col("y") - y).abs() < far)
        & ((pl.col("z") - z).abs() < 250)).select((pl.col("x") - x).alias("dx"), (pl.col("y") - y).alias("dy"))

    def passed(r, ang):
        cx, cy = r * math.cos(ang), r * math.sin(ang)
        return near.filter((pl.col("dx") - cx) ** 2 + (pl.col("dy") - cy) ** 2 < 130 ** 2).height

    bearings = [enemy + i * 2 * math.pi / CAM_BEARINGS for i in range(CAM_BEARINGS)]
    dist, ang = CAM_DISTS[-1], enemy
    for d in CAM_DISTS:
        best = 0
        for b in bearings:
            free = min(passed(r, b) for r in range(250, d + 1, 150))
            score = free * (1 + 0.8 * math.cos(b - enemy))
            if score > best:
                best, dist, ang = score, d, b
        if best:
            break
    pitch = math.degrees(math.atan2(CAM_HEIGHT - CAM_AIM, dist))  # positivo = para baixo
    yaw = math.degrees(math.atan2(-math.sin(ang), -math.cos(ang)))
    return [round(x + dist * math.cos(ang), 1), round(y + dist * math.sin(ang), 1), round(z + CAM_HEIGHT, 1),
            round(pitch, 1), round(yaw, 1)]


RESPAWN_MARGIN = 32  # ticks depois de renascer antes de mandar a camera para o jogador


def avoid_absent_player(demo, h, hero_id):
    """Ajusta o comeco do clipe para o jogador ja estar vivo no mapa quando a camera for para ele.

    Enquanto espera para renascer, o heroi nao existe no mapa, e mandar a camera para ele derruba o Deadlock
    (client.dll, visto em 29/11/2026). Se ele nao volta antes do lance, `player_ready` fica False.
    """
    import polars as pl

    ticks = demo.player_ticks.filter(
        (pl.col("hero_id") == hero_id) & pl.col("is_alive")
        & pl.col("tick").is_between(h["tick_start"], h["tick_first"]))["tick"]
    first = ticks.min()
    h["player_ready"] = first is not None
    if first is None or first <= h["tick_start"] + 1 or h.get("camera"):
        # camera no objetivo nao depende do jogador, so o plano B dela depende
        if h.get("camera"):
            h["player_ready"] = first is not None and first <= h["tick_start"] + 1
        return
    h["tick_start"] = min(first + RESPAWN_MARGIN, h["tick_first"])


def first_guardian(demo):
    """(tick, time, entity_id, (x, y, z)) do primeiro Guardian que caiu, ou None.

    No replay o Guardian e o "trooper_boss"; ele some da lista quando morre (a vida nao chega a 0 nela).
    """
    import polars as pl

    df = demo.troopers.filter(pl.col("trooper_type") == "trooper_boss")
    if not df.height:
        return None
    over = demo.game_over_tick or demo.total_ticks
    last = (df.group_by("entity_id", "team_num").agg(pl.col("tick", "x", "y", "z").sort_by("tick").last())
            # quem ficou de pe continua na lista ate o fim da partida
            .filter(pl.col("tick") < over - demo.tick_rate).sort("tick"))
    if not last.height:
        return None
    r = last.row(0, named=True)
    return r["tick"], r["team_num"], r["entity_id"], (r["x"], r["y"], r["z"])


def first_objective(demo, kind):
    """(tick, time, entity_id, (x, y, z)) da primeira queda de um objetivo "walker" ou "patron", ou None."""
    import polars as pl

    df = demo.objectives.filter((pl.col("objective_type") == kind) & (pl.col("health") <= 0))
    if kind == "patron":
        df = df.filter(pl.col("phase") == PATRON_FINAL_PHASE)
    if not df.height:
        return None
    r = df.sort("tick").row(0, named=True)
    return r["tick"], r["team_num"], r["entity_id"], (r["x"], r["y"], r["z"])


def last_hitter(demo, tick, team, entity_id, players):
    """Heroi inimigo que deu o ultimo golpe no objetivo; None se nenhum jogador bateu nele."""
    import polars as pl

    enemies = [h for h, p in players.items() if p["team_num"] != team]
    rate = demo.tick_rate
    hits = demo.damage.filter(
        (pl.col("victim_entity_id") == entity_id)
        & pl.col("tick").is_between(int(tick - HIT_WINDOW_S * rate), int(tick + rate))
        & pl.col("attacker_hero_id").is_in(enemies)).sort("tick", maintain_order=True)
    return hits.row(-1, named=True)["attacker_hero_id"] if hits.height else None


def find_highlights(demo_path, window_s=20.0, min_kills=2, before_s=8.0, min_assists=0, moments=()):
    """Devolve {"demo", "match", "tick_rate", "total_kills", "players", "highlights": [...], "missing": [...]}.

    Um destaque e uma sequencia de abates e assistencias do mesmo jogador, com no maximo `window_s`
    segundos entre um e outro, que tenha pelo menos `min_kills` abates e `min_assists` assistencias.
    Com min_assists = 0 as assistencias nem entram na conta (so multi-kills).

    `moments` sao chaves de MOMENTS para incluir tambem esses lances na lista. Os que o replay nao tem
    (ou que nao deu para ler) voltam em "missing".
    """
    count_assists = min_assists > 0
    import boon  # importado aqui: demora um pouco e so e preciso na analise

    demo = boon.Demo(str(demo_path))
    rate = demo.tick_rate
    # so quem joga: espectadores vem com heroi 0 e "ganhariam" os abates das tropas
    players = {r["hero_id"]: r for r in demo.players.iter_rows(named=True)
               if r["hero_id"] and r["team_num"] in (2, 3)}
    try:
        hero_names = boon.hero_names()
    except Exception:
        hero_names = {}

    def name(hid):
        p = players.get(hid)
        return p["player_name"] if p else f"heroi {hid}"

    def clock(tick):
        try:
            c = demo.tick_to_match_clock(tick)
        except Exception:
            c = None
        return c or demo.tick_to_clock_time(tick)

    kills = demo.kills.sort("tick")
    # eventos por jogador: (tick, vitima, "kill" ou "assist")
    events = {}
    for k in kills.iter_rows(named=True):
        vic, att = k["victim_hero_id"], k["attacker_hero_id"]
        if att in players and att != vic:
            events.setdefault(att, []).append({"tick": k["tick"], "victim": vic, "kind": "kill"})
        if count_assists:
            for a in k.get("assister_hero_ids") or []:
                if a in players and a not in (att, vic):
                    events.setdefault(a, []).append({"tick": k["tick"], "victim": vic, "kind": "assist"})

    def entry_id(p):
        sid = p.get("steam_id") or 0
        return sid - STEAM64_BASE if sid > STEAM64_BASE else sid

    def entry(kind, hid, t0, t1, n_kills, n_assists, victims):
        return {
            "kind": kind,
            "player": name(hid),
            "account_id": entry_id(players[hid]),
            "hero": hero_names.get(hid, str(hid)) if isinstance(hero_names, dict) else str(hid),
            "kills": n_kills,
            "assists": n_assists,
            "victims": victims,
            "clock": clock(t0),
            "span_s": round((t1 - t0) / rate, 1),
            "tick_first": t0,
            "tick_last": t1,
            "tick_start": max(0, int(t0 - before_s * rate)),
        }

    found = []
    for att, ks in events.items():
        ks.sort(key=lambda e: e["tick"])
        group = [ks[0]]
        for k in ks[1:] + [None]:
            if k is not None and (k["tick"] - group[-1]["tick"]) / rate <= window_s:
                group.append(k)
                continue
            n_kills = sum(g["kind"] == "kill" for g in group)
            if n_kills >= min_kills and len(group) - n_kills >= min_assists and len(group) >= 1:
                t0, t1 = group[0]["tick"], group[-1]["tick"]
                found.append(entry("multi", att, t0, t1, n_kills, len(group) - n_kills,
                                   [name(g["victim"]) + ("" if g["kind"] == "kill" else " (assist.)")
                                    for g in group]))
            if k is not None:
                group = [k]

    def moment(kind):
        if kind == "first_kill":
            for k in kills.iter_rows(named=True):
                vic, att = k["victim_hero_id"], k["attacker_hero_id"]
                if att in players and vic in players and players[att]["team_num"] != players[vic]["team_num"]:
                    return entry(kind, att, k["tick"], k["tick"], 1, 0, [name(vic)])
            return None
        if kind == "first_guardian":
            what, down = "Guardian", first_guardian(demo)
        elif kind == "first_walker":
            what, down = "Walker", first_objective(demo, "walker")
        else:
            what, down = "Patrono", first_objective(demo, "patron")
        if not down:
            return None
        tick, team, entity_id, pos = down
        hid = last_hitter(demo, tick, team, entity_id, players)
        if hid is None:
            return None
        h = entry(kind, hid, tick, tick, 0, 0, [f"{what} do time {boon.team_names().get(team, team)}"])
        try:
            h["camera"] = objective_camera(demo, team, pos)
        except Exception as e:  # sem camera propria, a gravacao segue o jogador
            print(f"camera {kind}: {e!r}")
        return h

    missing = []
    for kind in MOMENTS:
        if kind not in moments:
            continue
        try:
            m = moment(kind)
        except Exception as e:  # um replay sem esses dados nao pode derrubar a busca de multi-kills
            m = None
            print(f"{kind}: {e!r}")
        if m:
            found.append(m)
        else:
            missing.append(MOMENTS[kind])
    by_account = {entry_id(p): hid for hid, p in players.items()}
    for h in found:
        try:
            avoid_absent_player(demo, h, by_account[h["account_id"]])
        except Exception as e:
            h["player_ready"] = False  # na duvida, nao arrisca derrubar o jogo
            print(f"presenca de {h['player']}: {e!r}")
    found.sort(key=lambda f: f["tick_first"])
    return {
        "demo": str(Path(demo_path).resolve()),
        "match": Path(demo_path).stem,
        "tick_rate": rate,
        "total_kills": kills.height,
        "players": len(players),
        "highlights": found,
        "missing": missing,
    }
