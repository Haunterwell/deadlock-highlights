import unittest
from types import SimpleNamespace
from unittest import mock

import boon
import polars as pl

import app as app_module
from dlh import game as gm
from dlh.analyze import MOMENTS, find_highlights
from dlh.recorder import clip_name, describe, set_camera

KILL = {"tick": pl.Int32, "victim_hero_id": pl.Int64, "attacker_hero_id": pl.Int64,
        "assister_hero_ids": pl.List(pl.Int64)}


def walkway(x, y, z, dx, dy, length=1300):
    rs = range(0, length, 20)
    return pl.DataFrame({"x": [float(x + r * dx) for r in rs], "y": [float(y + r * dy) for r in rs],
                         "z": [float(z)] * len(rs), "is_alive": [True] * len(rs), "hero_id": [99] * len(rs), "tick": [0] * len(rs)})


def presence(hero, spans):
    ticks = [t for a, b in spans for t in range(a, b)]
    return pl.DataFrame({"x": [0.0] * len(ticks), "y": [0.0] * len(ticks), "z": [0.0] * len(ticks),
                         "is_alive": [True] * len(ticks), "hero_id": [hero] * len(ticks), "tick": ticks})


def fake_demo():
    return SimpleNamespace(
        tick_rate=64, game_over_tick=100_000, total_ticks=102_000,
        tick_to_match_clock=lambda t: "1:00",
        players=pl.DataFrame({"hero_id": [0, 10, 20], "player_name": ["espectador", "ana", "bia"],
                              "team_num": [1, 2, 3], "steam_id": [1, 2, 3]}),
        # o primeiro abate e de uma tropa (heroi 0): nao vale
        kills=pl.DataFrame([(500, 10, 0, []), (900, 10, 20, []), (5000, 20, 10, [])], schema=KILL, orient="row"),
        # guardian 1 cai no tick 8000; o 2 fica de pe ate o fim
        troopers=pl.DataFrame({
            "tick": [1, 8000, 1, 100_000, 1, 300],
            "trooper_type": ["trooper_boss"] * 4 + ["trooper"] * 2,
            "entity_id": [1, 1, 2, 2, 3, 3], "team_num": [2, 2, 3, 3, 2, 2],
            "x": [0.0] * 6, "y": [-1800.0] * 6, "z": [300.0] * 6}),
        # o patrono chega a 0 na transformacao (fase 2) e so cai de vez na fase final (1)
        objectives=pl.DataFrame({
            "tick": [9000, 9500, 30_000, 60_000], "objective_type": ["walker", "walker", "patron", "patron"],
            "health": [0, 0, 0, 0], "phase": [0, 0, 2, 1], "team_num": [3, 2, 2, 2], "entity_id": [4, 5, 6, 6],
            "x": [0.0] * 4, "y": [5000.0] * 4, "z": [400.0] * 4}),
        player_ticks=walkway(0, -1800, 300, 1, 0),  # so da para chegar ao guardian pelo +x
        # no guardian 1: bia bate, depois um aliado do guardian e por fim uma tropa
        damage=pl.DataFrame({
            "tick": [7990, 7995, 8000, 9000, 60_000], "victim_entity_id": [1, 1, 1, 4, 6],
            "attacker_hero_id": [20, 10, 0, 10, 20]}),
    )


def run(demo, moments=tuple(MOMENTS), **kw):
    with mock.patch.object(boon, "Demo", lambda p: demo):
        return find_highlights("123.dem", moments=moments, **kw)


class MomentTests(unittest.TestCase):
    def test_all_moments(self):
        res = run(fake_demo())
        got = {h["kind"]: (h["tick_first"], h["player"]) for h in res["highlights"]}
        self.assertEqual(got, {"first_kill": (900, "bia"), "first_guardian": (8000, "bia"),
                               "first_walker": (9000, "ana"), "patron": (60_000, "bia")})
        self.assertEqual(res["missing"], [])

    def test_only_selected(self):
        self.assertEqual([h["kind"] for h in run(fake_demo(), ["patron"])["highlights"]], ["patron"])
        self.assertEqual(run(fake_demo(), [])["highlights"], [])

    def test_missing_is_reported(self):
        d = fake_demo()
        d.objectives = d.objectives.filter(pl.col("phase") != 1)
        res = run(d)
        self.assertEqual(res["missing"], ["Patrono"])
        self.assertEqual(len(res["highlights"]), 3)

    def test_unreadable_data_does_not_break(self):
        d = fake_demo()
        del d.objectives
        with mock.patch("builtins.print"):
            res = run(d)
        self.assertEqual(res["missing"], ["1º Walker", "Patrono"])

    def test_spectator_never_gets_highlights(self):
        res = run(fake_demo(), [], min_kills=1)
        self.assertEqual({h["player"] for h in res["highlights"]}, {"ana", "bia"})

    def test_camera_goes_to_open_side_and_looks_back(self):
        h = run(fake_demo(), ["first_guardian"])["highlights"][0]
        x, y, z, pitch, yaw = h["camera"]
        self.assertEqual((x, y, z), (1000.0, -1800.0, 650.0))
        self.assertAlmostEqual(abs(yaw), 180)
        self.assertTrue(5 < pitch < 30)

    def test_camera_comes_closer_in_tight_places(self):
        d = fake_demo()
        d.player_ticks = walkway(0, -1800, 300, 0, 1, length=720)
        x, y, *_ = run(d, ["first_guardian"])["highlights"][0]["camera"]
        self.assertEqual(x, 0)
        self.assertTrue(-1800 + 550 <= y <= -1800 + 850)

    def test_kills_follow_the_player(self):
        self.assertNotIn("camera", run(fake_demo(), ["first_kill"])["highlights"][0])

    def test_recorder_camera_and_fallback(self):
        h = run(fake_demo(), ["first_guardian"])["highlights"][0]
        for refused in (False, True):
            game, log = mock.Mock(), mock.Mock()
            game.wait_log.return_value = refused
            set_camera(game, h, log, None)
            sent = [c.args for c in game.send.call_args_list]
            self.assertRegex(sent[0][-1], r"^spec_goto 1000 -1800 650 11.3 -?180$")
            self.assertEqual(len(sent), 2 if refused else 1)
            if refused:
                self.assertIn("spec_autodirector 1", sent[1])  # bia nao esta no mapa
                h["player_ready"] = True
                set_camera(game, h, log, None)
                self.assertIn('spec_player "bia"', game.send.call_args.args)

    def test_clip_waits_for_respawn(self):
        # bia (heroi 20) mata no tick 900; o clipe comecaria no 388
        d = fake_demo()
        d.player_ticks = presence(20, [(0, 1000)])
        h = run(d, ["first_kill"])["highlights"][0]
        self.assertEqual((h["tick_start"], h["player_ready"]), (388, True))
        d.player_ticks = presence(20, [(0, 100), (600, 1000)])  # renasce no 600
        h = run(d, ["first_kill"])["highlights"][0]
        self.assertEqual((h["tick_start"], h["player_ready"]), (632, True))
        d.player_ticks = presence(20, [(0, 100), (890, 1000)])  # renasce em cima do lance
        self.assertEqual(run(d, ["first_kill"])["highlights"][0]["tick_start"], 900)

    def test_absent_player_never_gets_the_camera(self):
        d = fake_demo()
        d.player_ticks = presence(20, [(0, 100)])  # abate postumo
        h = run(d, ["first_kill"])["highlights"][0]
        self.assertEqual((h["tick_start"], h["player_ready"]), (388, False))
        game = mock.Mock()
        set_camera(game, h, mock.Mock(), None)
        sent = " ".join(game.send.call_args.args)
        self.assertNotIn("spec_player", sent)
        self.assertIn("spec_autodirector 1", sent)

    def test_objective_keeps_start_but_marks_player(self):
        h = run(fake_demo(), ["first_guardian"])["highlights"][0]
        self.assertEqual((h["tick_start"], h["player_ready"]), (8000 - 512, False))

    def test_clip_names(self):
        for h in run(fake_demo())["highlights"]:
            self.assertNotIn("kills", clip_name("123", 1, h, ".mp4"))
            self.assertTrue(describe(h).startswith(MOMENTS[h["kind"]]))
        multi = {"kind": "multi", "clock": "16:17", "player": "ana", "kills": 2, "assists": 1, "victims": []}
        self.assertEqual(clip_name("123", 3, multi, ".mp4"), "123_03_16-17_ana_2kills_1assists.mp4")
        self.assertEqual(clip_name("123", 3, dict(multi, kind="patron"), ".mp4"), "123_03_16-17_ana_patrono.mp4")


class MomentOptionTests(unittest.TestCase):
    def test_checkboxes_go_to_config_and_rows_show_kind(self):
        for target, name in ((app_module.App, "check_all"), (app_module.App, "refresh_replays"),
                             (gm, "save_config")):
            p = mock.patch.object(target, name)
            p.start()
            self.addCleanup(p.stop)
        a = app_module.App()
        self.addCleanup(a.destroy)
        a.withdraw()
        self.assertEqual(set(a.v_moments), set(MOMENTS))
        for k, v in a.v_moments.items():
            v.set(k == "patron")
        a.save()
        self.assertEqual([k for k in MOMENTS if a.cfg[k]], ["patron"])
        res = run(fake_demo(), min_kills=1)
        with mock.patch.object(a, "current_replay", return_value=SimpleNamespace(name="123.dem")), \
                mock.patch.object(a, "run_bg", side_effect=lambda work, done: done(res)):
            a.analyze()
        kinds = [a.tree.set(i, "kind") for i in a.tree.get_children()]
        self.assertEqual(len(kinds), 6)  # 4 momentos + 2 abates soltos
        self.assertEqual(set(kinds), set(MOMENTS.values()) | {"Sequência"})


if __name__ == "__main__":
    unittest.main()
