import tempfile
import time
import unittest
from pathlib import Path

from PIL import Image

from overlay.history import History
from overlay.names import NameMatcher, resolve
from overlay.recognizer import Recognizer, State
from overlay.usage import UsageDB


class TestMyPartyRead(unittest.TestCase):
    """選出画面の自分のポケモンの名前: 一部だけ読めた (確かさの低い) 読み取りは、確かに読めたら置き換える"""

    def make(self, reads):
        u = UsageDB()
        st = State(u)
        st.icons = None
        rec = Recognizer.__new__(Recognizer)
        rec.state, rec.battle_no, rec.pending, rec.my_icon_cache = st, 1, {}, {}
        rec.preview_opp, rec.preview_my, rec.preview_my_score = [None] * 6, [None] * 6, [0.0] * 6
        rec.battle_seen, rec.last_preview_seen = False, time.time()
        rec.opp_icons_changed = lambda *a: False
        rec.champ = type("NoChamp", (), {"available": lambda self, *a: False})()  # 画像の比較は使わない
        names = sorted({resolve(k, u).get("species") for k in u.roster()} - {None})
        rec.matcher = NameMatcher(names, min_ratio=0.72)
        self.reads = reads  # 枠ごとの、フレームごとの読み取り結果
        self.frame_no = 0

        def ocr(frame, r, scale):
            i = round((r["y"] - 0.1) / 0.1)
            seq = self.reads[i]
            return [seq[min(self.frame_no, len(seq) - 1)]]
        rec._ocr_rect = ocr
        return rec, st

    def run_frames(self, rec, frames, cfg=None):
        pv = {"count": 6, "auto_my_party": True,
              "opp_first": {"x": 0.8, "y": 0.1, "w": 0.05, "h": 0.05}, "opp_last": {"x": 0.8, "y": 0.6, "w": 0.05, "h": 0.05},
              "my_first": {"x": 0.1, "y": 0.1, "w": 0.1, "h": 0.05}, "my_last": {"x": 0.1, "y": 0.6, "w": 0.1, "h": 0.05}}
        cfg = cfg or {"layout": "phone"}
        import overlay.recognizer as R
        saved = R.save_config
        R.save_config = lambda c: None
        try:
            for self.frame_no in range(frames):
                rec.process_preview(Image.new("RGB", (200, 100)), cfg, pv, 1.0)
        finally:
            R.save_config = saved

    def test_partial_read_is_replaced(self):
        names = ["ガブリアス", "ボーマンダ", "シャリタツ", "ヘイラッシャ", "ドドゲザン"]
        rec, st = self.make([[n] for n in names] + [["ーフィア", "ニンフィア"]])
        self.run_frames(rec, 1)
        self.assertEqual(resolve(st.parties["me"][-1], st.usage)["species"], "リーフィア")  # 1 回目は読み違い
        self.run_frames(rec, 2)
        self.assertEqual(resolve(st.parties["me"][-1], st.usage)["species"], "ニンフィア")  # はっきり読めたら直る

    def test_sure_read_is_not_replaced(self):
        rec, st = self.make([["ガブリアス", "ガブリアス"], ["ボーマンダ", "ボーマンダ"], ["シャリタツ"], ["ヘイラッシャ"],
                             ["ドドゲザン"], ["ニンフィア", "ーフィア"]])
        self.run_frames(rec, 2)
        self.assertEqual(resolve(st.parties["me"][-1], st.usage)["species"], "ニンフィア")

    def test_unread_slot_keeps_saved_member(self):
        # 6 匹目が読めなくても、設定画面で入れたポケモンは消さない
        rec, st = self.make([["ヤバソチャ"], ["ドリュウズ"], ["バンギラス"], ["ムクホーク"], ["ミロカロス"], ["???"]])
        st.set_party("me", ["ヤバソチャ", "ドリュウズ", "バンギラス", "ムクホーク", "ミロカロス", "ガブリアス"])
        self.run_frames(rec, 3)
        self.assertEqual(len(st.parties["me"]), 6)
        self.assertEqual(st.parties["me"][-1], "ガブリアス")

    def test_remembered_form(self):
        # 対戦の履歴で直して覚えた姿 (色違いののびたすがた) を、選出画面の「シャリタツ」に使う
        rec, st = self.make([["シャリタツ"], ["ヘイラッシャ"], ["ボーマンダ"], ["ニンフィア"], ["キラフロル"], ["ドドゲザン"]])
        self.run_frames(rec, 1, {"layout": "switch", "my_forms": {"シャリタツ": "Tatsugiri-Stretchy"}})
        self.assertEqual(st.parties["me"][0], "Tatsugiri-Stretchy")

    def test_image_beats_remembered_form(self):
        # 絵ではっきり別の姿と分かれば (姿を替えた)、覚えた姿より絵を優先。はっきりしなければ覚えた姿
        rec, st = self.make([["シャリタツ"], ["ヘイラッシャ"], ["ボーマンダ"], ["ニンフィア"], ["キラフロル"], ["ドドゲザン"]])
        cfg = {"layout": "switch", "my_forms": {"シャリタツ": "Tatsugiri-Stretchy"}}
        rec.form_by_image = lambda crop, key, **kw: "Tatsugiri-Droopy"
        self.assertEqual(rec.remembered_form("シャリタツ", cfg, icon=object()), "Tatsugiri-Droopy")
        rec.form_by_image = lambda crop, key, **kw: None
        self.assertEqual(rec.remembered_form("シャリタツ", cfg, icon=object()), "Tatsugiri-Stretchy")
        self.assertEqual(rec.remembered_form("シャリタツ", {}, icon=object()), "シャリタツ")


class TestLearnMyForm(unittest.TestCase):
    def test_learn_from_history_edit(self):
        import overlay.server as S
        app = type("A", (), {})()
        app.usage, app.cfg = UsageDB(), {}
        saved = S.save_config
        S.save_config = lambda c: None
        try:
            S.learn_my_form(app, {"form": {"side": "me", "from": "Tatsugiri", "to": "Tatsugiri-Stretchy"}})
            S.learn_my_form(app, {"form": {"side": "opp", "from": "Rotom", "to": "Rotom-Wash"}})  # 相手は覚えない
            S.learn_my_form(app, {"replace": {"side": "me", "from": "Leafeon", "to": "Sylveon"}})  # 姿違いの無いポケモン
        finally:
            S.save_config = saved
        self.assertEqual(app.cfg["my_forms"], {"シャリタツ": "Tatsugiri-Stretchy"})


if __name__ == "__main__":
    unittest.main()


class TestBattleScreen(unittest.TestCase):
    """対戦画面の判定: 名前欄の地の色 (相手は赤ピンク・自分は青) と白い文字。背景には左右されない"""

    def frame(self, opp_color, me_color, text=True, bg=(200, 190, 60)):
        from PIL import ImageDraw
        from overlay.config import PRESETS
        im = Image.new("RGB", (1920, 1080), bg)
        d = ImageDraw.Draw(im)
        for r in PRESETS["switch"]["regions"]:
            box = (r["x"] * 1920, r["y"] * 1080, (r["x"] + r["w"]) * 1920, (r["y"] + r["h"]) * 1080)
            d.rectangle(box, fill=opp_color if r["side"] == "opp" else me_color)
            if text:  # 白い名前の文字 (の代わりの線)
                for k in range(5):
                    x = box[0] + 10 + k * 30
                    d.rectangle((x, box[1] + 8, x + 12, box[3] - 8), fill=(255, 255, 255))
        return im

    def test_color(self):
        from overlay.autofit import battle_hud_visible
        from overlay.config import PRESETS
        regs = PRESETS["switch"]["regions"]
        for bg in ((200, 190, 60), (30, 60, 200), (80, 80, 80)):  # 対戦する場所の背景が違っても
            self.assertTrue(battle_hud_visible(self.frame((185, 75, 90), (84, 103, 195), bg=bg), regs))
        self.assertFalse(battle_hud_visible(self.frame((70, 70, 65), (64, 60, 115)), regs))  # 選出画面の同じ位置
        self.assertFalse(battle_hud_visible(self.frame((185, 75, 90), (84, 103, 195), text=False), regs))  # 文字が無い
        self.assertFalse(battle_hud_visible(self.frame((70, 70, 65), (84, 103, 195)), regs))  # 青だけ (コート等)

    def test_names_fallback_holds(self):
        rec = Recognizer.__new__(Recognizer)
        rec.state = State(UsageDB())
        rec.last_hud_alt_try = rec.last_hud_name_try = rec.hud_hold_until = 0.0
        calls = []
        rec.names_match_parties = lambda frame, cfg: calls.append(1) or True
        cfg = {"layout": "switch", "regions": [], "regions_fitted": True}
        frame = Image.new("RGB", (1920, 1080))
        self.assertTrue(rec.battle_screen(frame, cfg))   # 色で分からなくても名前で
        self.assertTrue(rec.battle_screen(frame, cfg))   # 数秒は名前を読まずにそのまま
        self.assertEqual(len(calls), 1)


class TestOppNickname(unittest.TestCase):
    """相手のニックネームは保存せず、その対戦の間だけ覚える"""

    def test_opp_nick_not_saved(self):
        from overlay.nicknames import NicknameDB
        with tempfile.TemporaryDirectory() as d:
            db = NicknameDB(Path(d) / "nick.json")
            st = State(UsageDB(), nicknames=db)
            st.add_unknown_nick("ポチ", "opp")
            st.label_nickname("ポチ", "ガブリアス")
            self.assertEqual(db.list(), [])  # 保存しない
            self.assertEqual(resolve(st.nick_match("ポチ", "opp"), st.usage)["species"], "ガブリアス")
            self.assertIsNone(st.nick_match("ポチ", "me"))
            st.reset()
            self.assertIsNone(st.nick_match("ポチ", "opp"))  # 次の対戦では忘れる
            st.label_nickname("タマ", "ニンフィア", side="me")
            self.assertEqual(len(db.list()), 1)  # 自分のは保存する
            self.assertFalse((Path(d) / "x").exists())


class TestMegaShape(unittest.TestCase):
    """メガリザードン X/Y は形で選ぶ (色違いの Y は黒いので、色で比べると X と取り違える)"""

    def test_shiny_mega_y_by_shape(self):
        import numpy as np
        from overlay.champ_icons import ChampionIcons
        c = ChampionIcons()
        if not (c.path("Charizard-Mega-X") and c.path("Charizard-Mega-Y")):
            self.skipTest("Champions の画像が無い")
        rec = Recognizer.__new__(Recognizer)
        rec.champ = c
        ic = Image.open(c.path("Charizard-Mega-Y")).convert("RGBA")
        ic = ic.crop(ic.getbbox())
        a = np.asarray(ic).astype(float)
        r, g, b = a[..., 0], a[..., 1], a[..., 2]
        orange = (r > g + 40) & (r > 128) & (b < 128)
        for i in range(3):
            a[..., i][orange] = 40  # 色違い風に黒くする
        ic = Image.fromarray(a.astype("uint8"), "RGBA")
        ic.thumbnail((76, 76))
        bg = Image.new("RGBA", (80, 96), (200, 90, 130, 255))
        bg.alpha_composite(ic, ((80 - ic.width) // 2, (96 - ic.height) // 2))
        self.assertEqual(rec.pick_mega_by_shape(bg.convert("RGB"), ["Charizard-Mega-X", "Charizard-Mega-Y"]),
                         "Charizard-Mega-Y")
