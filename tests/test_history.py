import json
import tempfile
import unittest
from pathlib import Path

from overlay.history import History, _base_key, party_groups, summarize
from overlay.recognizer import Recognizer, State
from overlay.usage import UsageDB


def usage():
    return UsageDB(Path(tempfile.mkdtemp()) / "u.json")


class TestResult(unittest.TestCase):
    def test_is_lose(self):
        # 結果画面の実測: 「LOSE」ははっきり読め、「WIN」は崩れやすい
        for t in ("LOSE", "LLOSE", "Lose.", "LOse", "LOSe"):
            self.assertTrue(Recognizer.is_lose(t), t)
        for t in ("Iwin-", "Win", "Wn", "WIn", "ツーー", ""):
            self.assertFalse(Recognizer.is_lose(t), t)


class TestHistory(unittest.TestCase):
    def setUp(self):
        self.u = usage()
        self.h = History(Path(tempfile.mkdtemp()) / "h.json")
        self.st = State(self.u)

    def play(self, me, opp, seen_me, seen_opp, result):
        self.h.start("switch")
        self.st.set_party("me", me)
        self.st.parties["opp"] = list(opp)
        for i, k in enumerate(seen_me):
            self.st.set_slot(f"me{i}", ident=k, side="me")
        for i, k in enumerate(seen_opp):
            self.st.set_slot(f"opp{i}", ident=k, side="opp")
        self.h.sync(self.st)
        if result:
            self.h.set_result(result)
        self.st.reset()
        self.st.slots.clear()

    def test_record_and_summary(self):
        me = ["Garchomp", "Lucario", "Armarouge", "Rillaboom"]
        self.play(me, ["Charizard", "Heatran"], ["Garchomp", "Lucario"], ["Charizard"], "win")
        self.play(me, ["Heatran", "Kingambit"], ["Garchomp", "Armarouge"], ["Heatran", "Kingambit"], "lose")
        self.play(me, ["Heatran"], ["Lucario"], [], None)  # 結果不明
        self.h.start("switch")  # 対戦が始まらなかった記録は残さない
        self.h.start("switch")
        recs = self.h.list()
        self.assertEqual([r["result"] for r in recs], ["win", "lose", None, None])
        s = summarize(recs, self.u)
        self.assertEqual(s["total"], {"battles": 2, "wins": 1, "losses": 1, "rate": 50.0, "unknown": 2})
        heat = next(r for r in s["opp_pokemon"] if r["key"] == "Heatran")
        self.assertEqual((heat["in_party"], heat["picked"], heat["win_rate_in_party"]), (2, 1, 50.0))
        chomp = next(r for r in s["my_pokemon"] if r["key"] == "Garchomp")
        self.assertEqual((chomp["picked"], chomp["win_rate_picked"]), (2, 50.0))
        # 保存して読み直しても同じ
        self.h.flush()
        self.assertEqual(len(History(self.h.path).list()), 4)

    def test_seen_with_different_form_counts_as_party_member(self):
        # パーティは「シャリタツ(たれたすがた)」、対戦画面ではただの「シャリタツ」と読めた → 同じポケモンとして選出に入る
        me = ["Tatsugiri-Droopy", "Dondozo", "Garchomp", "Lucario"]
        self.play(me, ["Heatran"], ["Tatsugiri", "Dondozo"], ["Heatran"], None)
        rec = self.h.list()[0]
        self.assertEqual(rec["seen"]["me"], ["Tatsugiri-Droopy", "Dondozo"])
        # 前の版で記録したもの (パーティと違うキー) も、読み直すとそろう
        rec["seen"]["me"] = ["Tatsugiri", "Dondozo"]
        self.h.flush()
        self.assertEqual(History(self.h.path).list()[0]["seen"]["me"], ["Tatsugiri-Droopy", "Dondozo"])

    def test_vague_party_key_takes_form_from_battle(self):
        # パーティは姿の分からない「シャリタツ」、対戦画面では「たれたすがた」と分かった → 姿の分かる方にそろえる
        # (姿の切り替え (⇄) の候補が減らないように)
        self.h.start("switch")
        self.st.parties["me"] = ["シャリタツ", "Dondozo"]
        self.st.set_slot("me0", ident="Tatsugiri-Droopy", side="me")
        self.st.parties["me"] = ["シャリタツ", "Dondozo"]  # 表示用にパーティへ足されたものは除く
        self.h.sync(self.st)
        rec = self.h.list()[0]
        self.assertEqual((rec["me"], rec["seen"]["me"]), (["Tatsugiri-Droopy", "Dondozo"], ["Tatsugiri-Droopy"]))
        self.h._dirty_at = 0
        self.h.sync(self.st)  # 毎フレーム書き換わらない
        self.assertEqual(self.h._dirty_at, 0)
        # 前の版で「シャリタツ」にそろえてしまった記録は、姿が分からないまま (姿の切り替えで直せる)
        rid = rec["id"]
        stored = next(r for r in self.h.records if r["id"] == rid)
        stored["me"], stored["seen"]["me"] = ["シャリタツ", "Dondozo"], ["シャリタツ"]
        self.assertTrue(self.h.edit(rid, form={"side": "me", "from": "シャリタツ", "to": "Tatsugiri-Stretchy"}))
        self.assertEqual(self.h.list()[0]["seen"]["me"], ["Tatsugiri-Stretchy"])

    def test_replace_misread_member(self):
        # パーティに誤検出 (ニンフィア → リーフィア) が入った → 別のポケモンに直す。選出・メガシンカも付いていく
        self.play(["Leafeon", "Garchomp", "Charizard"], ["Heatran"], ["Leafeon", "Garchomp"], [], "win")
        rid = self.h.list()[0]["id"]
        self.assertTrue(self.h.edit(rid, replace={"side": "me", "from": "Leafeon", "to": "Sylveon"}))
        rec = self.h.list()[0]
        self.assertEqual((rec["me"], rec["seen"]["me"]), (["Sylveon", "Garchomp", "Charizard"], ["Sylveon", "Garchomp"]))
        # 足りないポケモンを追加 (6 匹まで・同じポケモンは不可)
        self.assertTrue(self.h.edit(rid, add={"side": "me", "to": "Dondozo"}))
        self.assertEqual(self.h.list()[0]["me"], ["Sylveon", "Garchomp", "Charizard", "Dondozo"])
        self.assertFalse(self.h.edit(rid, add={"side": "me", "to": "Garchomp"}))
        self.assertTrue(self.h.edit(rid, add={"side": "me", "to": "Heatran"}))
        self.assertTrue(self.h.edit(rid, add={"side": "me", "to": "Kingambit"}))
        self.assertFalse(self.h.edit(rid, add={"side": "me", "to": "Lucario"}))
        # すでにパーティにいるポケモンには直せない
        self.assertFalse(self.h.edit(rid, replace={"side": "me", "from": "Sylveon", "to": "Garchomp"}))

    def test_seen_fills_unknown_icon_slot(self):
        # 相手のパーティに未登録のアイコン (?) が残ったまま、対戦にヒードランが出てきた → パーティにも選出にも入る
        self.play(["Garchomp"], ["Charizard", "icon:abc", "Kingambit"], ["Garchomp"], ["Heatran", "Charizard"], None)
        rec = self.h.list()[0]
        self.assertEqual(rec["opp"], ["Charizard", "Kingambit", "Heatran"])
        self.assertEqual(rec["seen"]["opp"], ["Heatran", "Charizard"])

    def test_party_groups(self):
        # パーティごとに分ける: 6 匹の組み合わせ (並び順は問わない)。シャリタツの姿が違えば別のパーティ。
        # 6 匹そろっていない・姿の分からない記録は、当てはまるパーティへ
        a = ["Tatsugiri-Stretchy", "Dondozo", "Salamence", "Sylveon", "Glimmora", "Kingambit"]
        b = ["Garchomp", "Lucario", "Armarouge", "Rillaboom", "Incineroar", "Amoonguss"]
        self.play(a, ["Heatran"], ["Dondozo"], [], "win")
        self.play(["Dondozo", "Tatsugiri-Stretchy", "Salamence", "Sylveon", "Glimmora", "Kingambit"], ["Heatran"], [], [], "lose")
        self.play(["Tatsugiri", "Dondozo", "Salamence", "Sylveon", "Glimmora", "Kingambit"], ["Heatran"], [], [], "win")  # そった
        self.play(a[:4], ["Heatran"], [], [], "win")  # 4 匹しか読めなかった
        self.play(["シャリタツ"] + a[1:], ["Heatran"], [], [], "lose")  # 姿が分からない
        self.play(b, ["Heatran"], [], [], "win")
        parties, assign = party_groups(self.h.list(), self.u)
        self.assertEqual([(x["records"], x["battles"], x["wins"]) for x in parties], [(4, 4, 2), (1, 1, 1), (1, 1, 1)])
        self.assertEqual(len(set(assign.values())), 3)

    def test_edit_and_delete(self):
        self.play(["Garchomp"], ["Heatran"], ["Garchomp"], ["Heatran"], None)
        rid = self.h.list()[0]["id"]
        self.assertTrue(self.h.edit(rid, result="lose"))
        self.assertEqual(self.h.list()[0]["result"], "lose")
        self.assertTrue(self.h.edit(rid, note="  トリル  展開に\n負け "))  # 余計な空白・改行は詰める
        self.assertEqual(self.h.list()[0]["note"], "トリル 展開に 負け")
        self.assertEqual(self.h.list()[0]["result"], "lose")  # メモだけ変えても勝敗はそのまま
        self.h.edit(rid, note="")
        self.assertNotIn("note", self.h.list()[0])
        self.assertTrue(self.h.delete(rid))
        self.assertEqual(self.h.list(), [])

    def test_base_key(self):
        self.assertEqual(_base_key("Charizard-Mega-Y", self.u), "Charizard")
        self.assertEqual(_base_key("Meowstic-M-Mega", self.u), "Meowstic")
        self.assertEqual(_base_key("Garchomp", self.u), "Garchomp")


if __name__ == "__main__":
    unittest.main()


class TestMegaForm(unittest.TestCase):
    def test_mega_form_recorded_and_derived(self):
        from overlay.history import mega_form_of
        u = usage()
        h = History(Path(tempfile.mkdtemp()) / "h.json")
        st = State(u)
        h.start("switch")
        st.set_party("me", ["Charizard", "Garchomp"])
        st.set_slot("me1", ident="Charizard", side="me")
        st.set_form("me1", "Charizard-Mega-X")  # メガシンカ
        h.sync(st)
        rec = h.list()[0]
        self.assertEqual(rec["mega"]["me"], "Charizard")
        self.assertEqual(rec["mega_form"]["me"], "Charizard-Mega-X")
        self.assertEqual(mega_form_of(rec, "me", u), "Charizard-Mega-X")
        # メガシンカ後の姿を記録していない (以前の版の) 記録: メガシンカ先が 1 つならそれ
        self.assertEqual(mega_form_of({"mega": {"opp": "Heatran"}}, "opp", u), "Heatran-Mega")


class TestMegaSummary(unittest.TestCase):
    def test_x_and_y_counted_separately(self):
        u = usage()
        base = {"me": ["Garchomp"], "opp": ["Charizard"], "seen": {"me": ["Garchomp"], "opp": ["Charizard"]},
                "started_at": "2026-12-05T20:00:00+09:00"}
        recs = [dict(base, id="a", result="win", mega={"opp": "Charizard"}, mega_form={"opp": "Charizard-Mega-X"}),
                dict(base, id="b", result="lose", mega={"opp": "Charizard"}, mega_form={"opp": "Charizard-Mega-Y"}),
                dict(base, id="c", result="lose", mega={"opp": "Charizard"}, mega_form={"opp": "Charizard-Mega-Y"})]
        rows = {r["key"]: (r["battles"], r["rate"]) for r in summarize(recs, u)["mega"]["opp"]}
        self.assertEqual(rows, {"Charizard-Mega-X": (1, 100.0), "Charizard-Mega-Y": (2, 0.0)})


class TestManualResult(unittest.TestCase):
    def test_manual_result_not_overwritten(self):
        """記録中の対戦を手で付け直したら、結果画面の自動判定で上書きしない"""
        h = History(Path(tempfile.mkdtemp()) / "h.json")
        rec = h.start("switch")
        rec["seen"]["me"].append("Garchomp")
        self.assertTrue(h.set_result("win"))       # 自動判定
        self.assertTrue(h.edit(rec["id"], result=None))  # 手で「結果不明」に
        self.assertFalse(h.set_result("lose"))     # 結果画面がまだ出ていても上書きしない
        self.assertIsNone(h.list()[0]["result"])
        self.assertTrue(h.edit(rec["id"], result="lose"))
        self.assertEqual(h.list()[0]["result"], "lose")


class TestRecordingLabel(unittest.TestCase):
    def test_recording_only_while_battle(self):
        import datetime
        import time
        from overlay.server import recording_id
        h = History(Path(tempfile.mkdtemp()) / "h.json")
        st = State(usage())
        rec = h.start("switch")
        rec["seen"]["me"].append("Garchomp")
        st.status["last_battle_at"] = time.time()
        self.assertEqual(recording_id(h, st), rec["id"])  # 対戦中
        h.set_result("win")
        self.assertIsNone(recording_id(h, st))  # 勝敗が分かったら記録中ではない
        h.edit(rec["id"], result=None)
        rec["started_at"] = (datetime.datetime.now().astimezone() - datetime.timedelta(minutes=10)).isoformat()
        st.status["last_battle_at"] = time.time() - 600
        self.assertIsNone(recording_id(h, st))  # 結果が読めないまま時間がたった


class TestEditSeen(unittest.TestCase):
    def test_edit_seen(self):
        h = History(Path(tempfile.mkdtemp()) / "h.json")
        rec = h.start("switch")
        rec.update(me=["Garchomp", "Lucario", "Armarouge", "Rillaboom", "Sneasler", "Indeedee-F"],
                   opp=["Charizard", "Heatran"])
        rec["seen"]["me"] = ["Garchomp"]
        rec["mega"]["me"], rec["mega_form"]["me"] = "Garchomp", "Garchomp-Mega"
        rid = rec["id"]
        h.edit(rid, seen={"me": ["Lucario", "Armarouge", "Mew"], "opp": ["Heatran"]})  # パーティにいないのは無視
        r = h.list()[0]
        self.assertEqual(r["seen"], {"me": ["Lucario", "Armarouge"], "opp": ["Heatran"]})
        self.assertEqual(r["mega"]["me"], "Garchomp")  # メガシンカの記録は選出とは別 (外しても変えない)
        h.edit(rid, seen={"me": ["Garchomp", "Lucario", "Armarouge", "Rillaboom", "Sneasler"]})
        self.assertEqual(len(h.list()[0]["seen"]["me"]), 4)  # 4 匹まで


class TestEditMega(unittest.TestCase):
    def test_edit_mega(self):
        h = History(Path(tempfile.mkdtemp()) / "h.json")
        rec = h.start("switch")
        rec.update(me=["Charizard", "Garchomp", "Lucario"], opp=["Heatran"])
        rec["seen"]["me"] = ["Garchomp"]
        rid = rec["id"]
        h.edit(rid, mega={"side": "me", "form": "Charizard-Mega-Y"})
        r = h.list()[0]
        self.assertEqual((r["mega"]["me"], r["mega_form"]["me"]), ("Charizard", "Charizard-Mega-Y"))
        self.assertEqual(r["seen"]["me"], ["Garchomp"])  # 選出は変えない
        h.edit(rid, mega={"side": "me", "form": "Garchomp-Mega"})  # 1 人 1 匹なので入れ替え
        self.assertEqual(h.list()[0]["mega"]["me"], "Garchomp")
        h.edit(rid, mega={"side": "me", "form": "Heatran-Mega"})  # 自分のパーティにいないので無視
        self.assertEqual(h.list()[0]["mega"]["me"], "Garchomp")
        h.edit(rid, mega={"side": "me", "form": None})
        self.assertIsNone(h.list()[0]["mega"]["me"])


class TestEditForm(unittest.TestCase):
    def test_edit_form(self):
        h = History(Path(tempfile.mkdtemp()) / "h.json")
        rec = h.start("switch")
        rec.update(me=["Tatsugiri", "Dondozo"], opp=["Heatran"])
        rec["seen"]["me"] = ["Tatsugiri"]
        rec["mega"]["me"], rec["mega_form"]["me"] = "Tatsugiri", "Tatsugiri-Curly-Mega"
        h.edit(rec["id"], form={"side": "me", "from": "Tatsugiri", "to": "Tatsugiri-Droopy"})
        r = h.list()[0]
        self.assertEqual(r["me"], ["Tatsugiri-Droopy", "Dondozo"])
        self.assertEqual(r["seen"]["me"], ["Tatsugiri-Droopy"])
        self.assertEqual((r["mega"]["me"], r["mega_form"]["me"]), ("Tatsugiri-Droopy", "Tatsugiri-Droopy-Mega"))
        h.edit(rec["id"], form={"side": "me", "from": "Dondozo", "to": "Heatran"})  # 別のポケモンには変えられない
        self.assertEqual(h.list()[0]["me"], ["Tatsugiri-Droopy", "Dondozo"])


class TestComboOrder(unittest.TestCase):
    def test_combo_in_party_order(self):
        u = usage()
        party = ["Dondozo", "Kingambit", "Sylveon", "Tatsugiri", "Charizard", "Garchomp"]
        recs = [{"id": "a", "started_at": "2026-12-05T20:00:00+09:00", "me": party, "opp": [], "result": "win",
                 "seen": {"me": ["Tatsugiri", "Sylveon", "Dondozo", "Kingambit"], "opp": []}}]
        combo = summarize(recs, u)["my_combos"][0]
        # 先発 (最初に出てきた 2 匹) と後発、それぞれパーティの順
        self.assertEqual([m["key"] for m in combo["lead"]], ["Sylveon", "Tatsugiri"])
        self.assertEqual([m["key"] for m in combo["back"]], ["Dondozo", "Kingambit"])

    def test_same_four_different_leads_are_separate(self):
        u = usage()
        party = ["Dondozo", "Kingambit", "Sylveon", "Tatsugiri"]
        mk = lambda i, seen, res: {"id": str(i), "started_at": "2026-12-05T20:00:00+09:00", "me": party, "opp": [],
                                   "result": res, "seen": {"me": seen, "opp": []}}
        recs = [mk(1, ["Tatsugiri", "Dondozo", "Sylveon", "Kingambit"], "win"),
                mk(2, ["Dondozo", "Tatsugiri", "Kingambit", "Sylveon"], "win"),   # 先発の左右・後発の順が違うだけ → 同じ
                mk(3, ["Sylveon", "Kingambit", "Tatsugiri", "Dondozo"], "lose")]  # 先発が違う → 別
        combos = summarize(recs, u)["my_combos"]
        self.assertEqual([(c["battles"], [m["key"] for m in c["lead"]]) for c in combos],
                         [(2, ["Dondozo", "Tatsugiri"]), (1, ["Kingambit", "Sylveon"])])


class TestSeasonFilter(unittest.TestCase):
    def test_list_by_period(self):
        h = History(Path(tempfile.mkdtemp()) / "h.json")
        for d in ("2026-11-30T23:00:00+09:00", "2026-12-01T21:00:00+09:00", "2026-12-02T00:30:00+09:00"):
            h.records.append({"id": d, "started_at": d, "me": [], "opp": [], "seen": {"me": [], "opp": []}, "result": "win"})
        self.assertEqual(len(h.list(start="2026-12-02")), 1)                       # M9 (12/2〜)
        self.assertEqual(len(h.list(start="2026-11-04", end="2026-12-01")), 2)     # M8 (11/4〜12/1)

    def test_fetch_seasons(self):
        import importlib
        import sys
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
        uu = importlib.import_module("update_usage")
        ends = {"M8": "01_12_2026", "M7": "03_11_2026"}
        calls = []

        def fake(url):
            calls.append(url)
            return {"date": ends[url.split("season=")[1]]}
        uu.get_json, saved = fake, uu.get_json
        uu.SEASONS_PATH, saved_path = Path(tempfile.mkdtemp()) / "s.json", uu.SEASONS_PATH
        try:
            uu.fetch_seasons(["Current", "M9", "M8", "M7"])
            s = {x["name"]: x for x in json.loads(uu.SEASONS_PATH.read_text(encoding="utf-8"))["seasons"]}
            self.assertEqual((s["M9"]["start"], s["M9"]["end"], s["M9"]["current"]), ("2026-12-02", None, True))
            self.assertEqual((s["M8"]["start"], s["M8"]["end"]), ("2026-11-04", "2026-12-01"))
            calls.clear()
            uu.fetch_seasons(["Current", "M9", "M8", "M7"])  # 終わったシーズンは問い合わせ直さない
            self.assertEqual(calls, [])
        finally:
            uu.get_json, uu.SEASONS_PATH = saved, saved_path


class TestResultByColor(unittest.TestCase):
    def test_gold_side_wins_when_text_unreadable(self):
        """文字が読めなくても、「WIN」の金色が多い側を勝ちとする"""
        from PIL import Image, ImageDraw
        from overlay.recognizer import Recognizer

        class NoText:
            default_scale = 2.0

            def recognize(self, img):
                return []
        st = State(usage())
        st.history = History(Path(tempfile.mkdtemp()) / "h.json")
        rec = st.history.start("switch")
        rec["seen"]["me"].append("Garchomp")
        r = Recognizer(st, lambda: {})
        r.ocr, r.battle_seen = NoText(), True
        img = Image.new("RGB", (1920, 1080), (30, 30, 60))
        d = ImageDraw.Draw(img)
        d.rectangle((1150, 600, 1650, 720), fill=(240, 220, 60))  # 右 (相手) に金色の「WIN」
        d.rectangle((1250, 730, 1550, 790), fill=(210, 30, 40))   # その下の赤いリボン
        for _ in range(3):  # 色だけで決めるときは 3 回続けて
            r.check_result(img, {}, 1.0)
        self.assertEqual(st.history.list()[0]["result"], "lose")

    def test_yellow_pokemon_is_not_win(self):
        """黄色いポケモン (色違いのヘイラッシャ等) を「WIN」の金色と取り違えない (赤いリボンが無い)"""
        from PIL import Image, ImageDraw
        from overlay.recognizer import Recognizer

        class NoText:
            default_scale = 2.0

            def recognize(self, img):
                return []
        st = State(usage())
        st.history = History(Path(tempfile.mkdtemp()) / "h.json")
        rec = st.history.start("switch")
        rec["seen"]["me"].append("Garchomp")
        r = Recognizer(st, lambda: {})
        r.ocr, r.battle_seen = NoText(), True
        img = Image.new("RGB", (1920, 1080), (30, 30, 60))
        ImageDraw.Draw(img).ellipse((150, 560, 800, 860), fill=(240, 220, 60))
        for _ in range(5):
            r.check_result(img, {}, 1.0)
        self.assertIsNone(st.history.list()[0]["result"])

    def test_command_menu_is_not_result(self):
        """対戦のコマンド画面 (黄色い「たたかう」) を、結果画面の金色と取り違えない"""
        from PIL import Image, ImageDraw
        from overlay.recognizer import Recognizer

        class MenuText:
            default_scale = 2.0

            def recognize(self, img):
                return ["たたかう"] if img.getpixel((img.width // 2, img.height // 2))[0] > 200 else []
        st = State(usage())
        st.history = History(Path(tempfile.mkdtemp()) / "h.json")
        rec = st.history.start("switch")
        rec["seen"]["me"].append("Garchomp")
        r = Recognizer(st, lambda: {})
        r.ocr, r.battle_seen = MenuText(), True
        img = Image.new("RGB", (1920, 1080), (30, 30, 60))
        ImageDraw.Draw(img).rectangle((1100, 560, 1880, 860), fill=(240, 220, 60))
        for _ in range(5):
            r.check_result(img, {}, 1.0)
        self.assertIsNone(st.history.list()[0]["result"])
