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


class TestHudRelearn(unittest.TestCase):
    """パネルの見本の作り直し: 1 回合わないだけでは作り直さない (メガシンカ直後も作り直さない)"""

    def test_relearn_only_after_repeated_mismatch(self):
        import overlay.autofit as A
        rec = Recognizer.__new__(Recognizer)
        rec.state = State(UsageDB())
        rec.last_hud_alt_try = rec.last_hud_name_try = rec.last_hud_learn = 0.0
        rec.hud_name_ok, rec.last_mega_at, rec.hud_hold_until = [], 0.0, 0.0
        reads = iter([True, False, True, True, True])  # 名前が読めない回があっても数え直さない
        rec.names_match_parties = lambda frame, cfg: next(reads)
        saved = (A.battle_hud_visible, A.has_user_templates, A.save_user_templates)
        learned = []
        A.battle_hud_visible = lambda *a, **k: False
        A.has_user_templates = lambda layout: False
        A.save_user_templates = lambda layout, frame, regions: learned.append(1) or 4
        cfg = {"layout": "switch", "regions": [], "regions_fitted": True}
        try:
            for expect in (True, False, True):
                rec.last_hud_name_try = rec.hud_hold_until = 0.0
                self.assertEqual(rec.battle_screen(None, cfg), expect)
            self.assertEqual(learned, [])  # 2 回では作り直さない
            rec.last_mega_at = time.time()  # メガシンカの直後は作り直さない
            rec.last_hud_name_try = rec.hud_hold_until = 0.0
            rec.battle_screen(None, cfg)
            self.assertEqual(learned, [])
            rec.last_mega_at = 0.0
            rec.last_hud_name_try = rec.hud_hold_until = 0.0
            rec.battle_screen(None, cfg)
            self.assertEqual(learned, [1])
            # 名前で確かめたあと数秒は、名前を読まなくても対戦画面
            rec.names_match_parties = lambda frame, cfg: self.fail("名前は読まない")
            self.assertTrue(rec.battle_screen(None, cfg))
        finally:
            A.battle_hud_visible, A.has_user_templates, A.save_user_templates = saved
