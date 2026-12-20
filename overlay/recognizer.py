"""画面を定期的に取得し、各領域の OCR → ポケモン名特定 → 状態更新を行う。"""
import copy
import difflib
import re
import io
import logging
import os

import numpy as np
import threading
import time

from PIL import Image

from .capture import create_capture
from .config import save_config
from .champ_icons import ChampionIcons
from .icons import ICON_DIR, IconDB, crop_with_margin
from .gender import crop as crop_rect
from .gender import detect_gender
from .names import (NameMatcher, base_stats, form_abilities_ja, gender_variant, is_mega, loose, mega_forms,
                    mega_forms_of, normalize, resolve, type_name_ja, types_of, with_gender)
from .nicknames import NicknameDB, clean_nick, looks_like_name, nick_key
from .type_icons import TypeIcons
from .ocr import create_ocr, preprocess

log = logging.getLogger(__name__)


class State:
    """オーバーレイに配信する状態。スレッド間で共有する。"""

    PARTY_SIZE = 6

    def __init__(self, usage_db, my_party=None, icons=None, nicknames=None):
        self.usage = usage_db
        self.nicknames = nicknames if nicknames is not None else NicknameDB()  # 自分のニックネーム (保存する)
        self.opp_nicks = NicknameDB(path=None)  # 相手のニックネーム: その対戦の間だけ覚える (保存しない)
        self.unknown_nicks = {}  # nick_key -> {"nick", "side"}: 何のポケモンか分からないニックネーム
        self.icons = icons     # IconDB (選出画面のアイコン照合)
        self.icon_crops = {}   # 未登録アイコンの切り出し画像 uid -> PIL.Image
        self.type_crops = {}   # uid -> ((左のタイプ 余白付き, 余白なし), (右のタイプ 余白付き, 余白なし))
        self.type_icons = TypeIcons()  # データ元のタイプアイコン 18 種 (むしも含む)
        self.history = None  # 対戦の履歴 (History)。main.py で設定
        self.icon_guess = {}   # uid -> {"types": [...], "cands": [...], "guess": キー or None}: タイプからの推定
        self.mega_used = {}    # side -> メガシンカしたポケモン (1 回の対戦で 1 人 1 匹まで)
        self.member_uid = {}   # 相手パーティの登録 -> 選出画面のアイコン (uid)。設定画面の「修正」に使う
        self.icon_fixed = {}   # uid -> 修正後のキー (選出画面の読み取りで上書きしない)
        self.lock = threading.Lock()
        self.slots = {}        # region id -> {"ident", "species", "side", "source", "updated"}
        # パーティ (識別子 = 採用率データのキー or 日本語名)。自分は config に保存、相手は対戦ごとにリセット
        self.parties = {"me": list(my_party or [])[: self.PARTY_SIZE], "opp": []}
        self.base_my = list(self.parties["me"])  # メガシンカ表示を戻すための元の自分パーティ
        self.debug = {}        # region id -> {"text", "match", "score"}
        self.status = {"capture": "未接続", "ocr": "-", "error": None, "fps": 0.0, "paused": False}
        # 負荷: 取得/OCR にかかった時間 (ms, 移動平均) と、このプログラム全体の CPU 使用率 (PC 全体に対する %)
        self.perf = {"grab_ms": None, "ocr_ms": None, "cpu_pct": None}
        self.frame = None
        self.version = 0

    def frame_jpeg(self):
        """設定画面のプレビュー用。要求されたときだけ JPEG 化する (配信中の無駄な負荷を避ける)。"""
        frame = self.frame
        if frame is None:
            return None
        thumb = frame.copy()
        thumb.thumbnail((1280, 720))
        buf = io.BytesIO()
        thumb.save(buf, "JPEG", quality=80)
        return buf.getvalue()

    def _resolve(self, ident):
        """識別子 → 表示情報。日本語の種族名なら採用率データの該当フォルムに寄せる。"""
        info = resolve(ident, self.usage)
        if info and not info["has_data"]:
            entry = self.usage.find_by_species(info["species"])
            if entry and normalize(info["display"]) == normalize(info["species"]):
                info = resolve(entry["key"], self.usage)
        return info

    def set_slot(self, region_id, ident=None, side="opp", source="auto", specific=False):
        """specific: 性別やフォルムまで確定した識別子 (パーティ内の同じ種族の表示も差し替える)"""
        with self.lock:
            if not ident:
                self.slots.pop(region_id, None)
            else:
                info = self._resolve(ident)
                self.slots[region_id] = {"ident": info["key"], "species": info["species"], "side": side,
                                         "source": source, "updated": time.time()}
                if is_mega(info["key"]) or specific:  # メガシンカ後・性別違いはパーティ表示も差し替える
                    mine = self.parties[side]
                    for i, m in enumerate(mine):
                        if self._resolve(m)["species"] == info["species"]:
                            mine[i] = info["key"]
                party = self.parties["opp"]
                if side == "opp":  # タイプから推定したポケモンが実際に出てきたら、そのアイコンとして覚える
                    for uid, g in list(self.icon_guess.items()):
                        if g.get("guess") and self._resolve(g["guess"])["species"] == info["species"]:
                            self._label_icon_locked(uid, g["guess"])
                            log.info("推定が当たったのでアイコンを登録: %s", info["display"])
                if side == "opp" and all(self._resolve(m)["species"] != info["species"] for m in party):
                    unknown = [m for m in party if m.startswith("icon:")]
                    if len(party) >= self.PARTY_SIZE and len(unknown) == 1:
                        # 選出画面の未登録アイコンが残り 1 つ → それがこのポケモンだと分かるので自動で覚える
                        self._label_icon_locked(unknown[0][5:], info["key"])
                        log.info("アイコンを自動登録: %s", info["display"])
                    elif len(party) < self.PARTY_SIZE:
                        party.append(info["key"])
            self.version += 1

    def _label_icon_locked(self, uid, key):
        crop = self.icon_crops.get(uid)
        if crop is not None and self.icons is not None and not self.icons.has_key(key):
            self.icons.add(crop, key)  # 選出画面のアイコンは 1 匹 1 枚 (毎回同じ絵なので 1 枚で足りる)
        self.icon_guess.pop(uid, None)
        self.parties["opp"] = [key if m == "icon:" + uid else m for m in self.parties["opp"]]

    def nick_match(self, text, side="me"):
        """ニックネーム → ポケモン。相手のはその対戦で教えてもらった分だけ (別の人の同じニックネームと混ざらないように)"""
        return (self.opp_nicks if side == "opp" else self.nicknames).match(text)

    def add_unknown_nick(self, nick, side, cands=None):
        """cands: 絵から見て近いポケモン (設定画面で候補のボタンにする)"""
        with self.lock:
            k = nick_key(nick)
            for k2, v in self.unknown_nicks.items():  # 1 文字だけ読み違えた同じニックネーム (田所浩二 / 田所浩三) はまとめる
                if k2 != k and v["side"] == side and len(k) >= 3 and \
                        difflib.SequenceMatcher(None, k, k2).ratio() >= 0.7:
                    k = k2
                    break
            item = self.unknown_nicks.setdefault(k, {"nick": clean_nick(nick), "side": side, "cands": []})
            if cands:
                item["cands"] = list(cands)

    def label_nickname(self, nick, name, side=None):
        """ニックネームに対応するポケモンを登録し、パーティ内の仮表示 (nick:) を置き換える。戻り値: 登録したキー"""
        with self.lock:
            info = self._resolve(name)
            if not info or not info.get("species"):
                return None
            key = info["key"]
            k = nick_key(nick)
            item = self.unknown_nicks.pop(k, None)
            if (side or (item or {}).get("side")) == "opp":
                self.opp_nicks.set(nick, key)  # 相手のニックネームは保存しない (この対戦の間だけ)
            else:
                self.nicknames.set(nick, key)
            for side in ("me", "opp"):
                self.parties[side] = [key if (m.startswith("nick:") and nick_key(m[5:]) == k) else m
                                      for m in self.parties[side]]
            self.base_my = [key if (m.startswith("nick:") and nick_key(m[5:]) == k) else m for m in self.base_my]
            self.version += 1
            return key

    def label_icon(self, uid, name):
        """選出画面の相手アイコンに名前を付ける (未登録の登録・推定や登録の間違いの修正)。戻り値: 登録したキー"""
        with self.lock:
            if uid not in self.icon_crops:
                return None
            info = self._resolve(name)
            if not info or not info.get("species"):
                return None
            key = info["key"]
            old = next((m for m, u in self.member_uid.items() if u == uid), None)
            crop = self.icon_crops[uid]
            if self.icons is not None:  # 間違って登録されていたアイコン (同じ絵で別の名前) は消す
                from .icons import template_feature
                feat = template_feature(crop)
                for it in self.icons.list():
                    if it["key"] != key and self._resolve(it["key"])["species"] != info["species"]:
                        idx = next(j for j, x in enumerate(self.icons.items) if x["id"] == it["id"])
                        if float(self.icons.features[idx] @ feat) >= 0.9:
                            self.icons.remove(it["id"])
                            log.info("間違っていたアイコンの登録を削除: %s", it["key"])
            self._label_icon_locked(uid, key)
            if old and old != "icon:" + uid:
                self.parties["opp"] = [key if m == old else m for m in self.parties["opp"]]
            self.member_uid.pop(old, None)
            self.member_uid[key] = uid
            self.icon_fixed[uid] = key
            self.version += 1
            return key

    def set_party(self, side, members):
        with self.lock:
            self.parties[side] = [m for m in members if m][: self.PARTY_SIZE * 2]
            if side == "me":
                self.base_my = list(self.parties["me"])
            self.version += 1

    def set_form(self, region_id, form_key):
        """メガシンカ等で場のポケモンの姿が変わった。スロットとパーティの表示を差し替える。"""
        with self.lock:
            slot = self.slots.get(region_id)
            if not slot or slot["ident"] == form_key:
                return
            slot["ident"] = form_key
            party = self.parties[slot["side"]]
            for i, m in enumerate(party):
                if self._resolve(m)["species"] == slot["species"]:
                    party[i] = form_key
            self.version += 1

    def reset(self):
        with self.lock:
            self.slots.clear()
            self.parties["opp"].clear()
            self.parties["me"] = list(self.base_my)  # メガシンカ表示を元に戻す
            self.icon_crops.clear()
            self.type_crops.clear()
            self.icon_guess.clear()
            self.unknown_nicks.clear()  # 未登録ニックネームの入力欄も対戦ごとに消す (登録済みのニックネームは残す)
            self.opp_nicks.items.clear()  # 相手のニックネームは対戦ごとに忘れる
            self.mega_used.clear()
            self.member_uid.clear()
            self.icon_fixed.clear()
            self.version += 1

    def snapshot(self, regions):
        with self.lock:
            slots = []
            for r in regions:
                s = self.slots.get(r["id"])
                info = self._resolve(s["ident"]) if s else None
                slots.append({
                    "id": r["id"], "label": r.get("label", r["id"]), "side": r.get("side", "opp"),
                    "species": s["species"] if s else None,
                    "display": info["display"] if info else None,
                    "sprite": info["sprite"] if info else None,
                    "source": s["source"] if s else None,
                    # メガシンカ後も採用率は元のポケモンのデータ (メガストーンの持ち物として集計されている)
                    "pokemon": (self.usage.get(info["key"]) or self.usage.find_by_species(info["species"])) if info else None,
                    "mega": is_mega(info["key"]) if info else False,
                    "form_abilities": form_abilities_ja(info["key"]) if info and is_mega(info["key"]) else [],
                    # 種族値は今の姿 (メガシンカ後ならメガシンカ後) のもの
                    "stats": base_stats(info["sprite"]) if info else None,
                    "debug": self.debug.get(r["id"]),
                })
            parties = {}
            guessed = {g["guess"] for g in self.icon_guess.values() if g.get("guess")}
            for side, members in self.parties.items():
                active = {s["species"] for s in self.slots.values() if s["side"] == side}
                parties[side] = [dict(self._resolve(m), active=self._resolve(m)["species"] in active,
                                      guess=side == "opp" and m in guessed,
                                      uid=self.member_uid.get(m) if side == "opp" else None)
                                 for m in members]
            guesses = {uid: {"types": [type_name_ja(t) if t else "?" for t in g["types"]],
                             "cands": [{"key": c, "display": self._resolve(c)["display"]} for c in g["cands"][:6]],
                             "guess": g.get("guess")}
                       for uid, g in self.icon_guess.items()}
            unknown = [dict(v, cands=[{"key": c, "display": self._resolve(c)["display"]} for c in v.get("cands", [])])
                       for v in self.unknown_nicks.values()]
            dbg = {k: v for k, v in self.debug.items() if k == "preview" or k.startswith(("my", "icon"))}
            return {"version": self.version, "slots": slots, "parties": parties, "unknown_nicks": unknown,
                    "preview_debug": dbg, "hud_debug": self.debug.get("hud"),
                    "icon_guesses": guesses,
                    "history": parties["opp"],  # 旧形式との互換
                    "status": dict(self.status), "perf": dict(self.perf), "usage_meta": self.usage.meta}


class Recognizer(threading.Thread):
    MY_SURE = 0.9  # 自分のポケモンの名前がこれ以上の確かさで読めたら読み直さない (名前の一部だけ (0.88) や似た名前は読み直す)

    def __init__(self, state: State, get_config):
        super().__init__(daemon=True)
        self.state = state
        self.get_config = get_config
        self.stop_event = threading.Event()
        self.reload_event = threading.Event()
        self.pending = {}  # region id -> (species, 連続回数)
        self.last_preview_seen = 0.0
        self.battle_no = 0
        self.preview_opp, self.preview_my = [], []
        self.preview_my_score = []  # 自分のポケモンの名前の読み取りの確かさ (低いものは読み直す)
        # 体力バー横の顔画像 (メガシンカ判定用)。種族ごとに「通常」と「メガシンカ後」の見た目を覚える
        self.portraits = IconDB(ICON_DIR.parent / "portraits")
        n = self.portraits.dedupe(lambda it: (self._portrait_group(it["key"]), self._portrait_side(it)),
                                  self.PORTRAIT_MAX)  # 以前の版で溜まった重複を整理
        if n:
            log.info("ほとんど同じ顔画像 %d 枚を整理しました", n)
        self.portrait_pending = {}  # region id -> (候補フォルム, 連続回数)
        self.champ = ChampionIcons()  # Champions のポケモン画像 (選出画面のアイコンの推定用)
        self.pending_nick = {}      # region id -> 未登録ニックネームを続けて読んだ回数
        self.layout_votes = {}      # 他の画面レイアウトで選出画面が読めた回数
        self.region_votes = {}      # 対戦画面の別の名前欄の位置で多く読めた回数
        self.autofit_job = None     # 設定画面から頼まれた範囲の自動調整
        self.last_hud_alt_try = 0.0
        self.last_hud_name_try = 0.0
        self.hud_hold_until = 0.0   # 名前で対戦画面と確かめたら、しばらくは対戦画面とみなす
        self._select_check = (None, False)
        self.last_layout_try = 0.0
        self.battle_seen = False    # 前の選出画面のあと、対戦画面でポケモンを読み取ったか (= 次の選出画面は新しい対戦)
        self.my_icon_cache = {}     # 選出画面の自分のポケモンの絵の判定結果 (対戦ごと)
        self.marker_db = IconDB(ICON_DIR.parent / "markers")  # 選出画面のマーカーの画像 (画面レイアウトごと)
        self.last_champ_margin = 0.0

    def _setup(self):
        cfg = self.get_config()
        self.capture = create_capture(cfg["capture"])
        self.ocr = create_ocr(cfg["ocr"])
        self.build_matcher(cfg)
        self.state.status.update(capture=self.capture.describe(), ocr=self.ocr.name, error=None)

    def build_matcher(self, cfg):
        """対戦画面の名前の照合に使う名前の一覧。Champions で使えるポケモン (データ元の一覧) だけにする
        (読み違いで Champions にいないポケモンにならないように)。一覧が無ければ全ポケモン。"""
        usage = self.state.usage
        roster = usage.roster()
        names = None
        if len(roster) >= 50:
            names = sorted({resolve(k, usage).get("species") for k in roster} - {None})
        self.matcher = NameMatcher(names, min_ratio=cfg.get("min_ratio", 0.72))
        self._matcher_roster = len(roster)

    def run(self):
        while not self.stop_event.is_set():
            try:
                self._setup()
                self.reload_event.clear()
                self._loop()
            except Exception as e:  # 設定ミス・OBS 未起動など。少し待って再試行
                log.warning("認識エラー: %s", e)
                self.state.status["error"] = str(e)
                self.stop_event.wait(3)

    def _loop(self):
        last = time.time()
        cpu_wall, cpu_proc = time.perf_counter(), time.process_time()
        ncpu = os.cpu_count() or 1
        perf = self.state.perf
        while not self.stop_event.is_set() and not self.reload_event.is_set():
            cfg = self.get_config()
            job = self.autofit_job
            if job is not None:  # 設定画面の「自動で合わせる」(OCR を使うので、認識と同じスレッドで動かす)
                self.autofit_job = None
                try:
                    job["result"] = self.autofit(self.capture.grab(), cfg)
                except Exception as e:
                    log.exception("自動調整に失敗")
                    job["result"] = {"ok": False, "messages": [f"エラー: {e}"]}
                job["event"].set()
                continue
            if self.state.status.get("paused"):
                self.stop_event.wait(0.5)
                continue
            t0 = time.perf_counter()
            frame = self.capture.grab()
            t1 = time.perf_counter()
            self.state.status["error"] = None
            self.process_frame(frame, cfg)
            if self.state.history is not None:
                self.state.history.sync(self.state)
            t2 = time.perf_counter()
            self.state.frame = frame

            perf["grab_ms"] = _ema(perf["grab_ms"], (t1 - t0) * 1000)
            perf["ocr_ms"] = _ema(perf["ocr_ms"], (t2 - t1) * 1000)
            if t2 - cpu_wall >= 2.0:  # 2 秒ごとに CPU 使用率を更新
                pt = time.process_time()
                perf["cpu_pct"] = round((pt - cpu_proc) / (t2 - cpu_wall) / ncpu * 100, 1)
                cpu_wall, cpu_proc = t2, pt

            now = time.time()
            self.state.status["fps"] = round(1 / max(now - last, 1e-3), 1)
            last = now
            self.stop_event.wait(max(0.0, cfg.get("interval_sec", 0.5) - (t2 - t0)))

    def request_autofit(self, timeout=120):
        """設定画面から: 認識スレッドに自動調整を頼んで、終わるまで待つ"""
        job = {"event": threading.Event(), "result": None}
        self.autofit_job = job
        if not job["event"].wait(timeout):
            self.autofit_job = None
            return {"ok": False, "messages": ["時間内に終わりませんでした (画面の取得が止まっていないか確認してください)"]}
        return job["result"]

    def autofit(self, frame, cfg):
        """今の画面から読み取り範囲を合わせて保存する。今のプリセットで合わなければ、他のプリセットを基準にも試す。"""
        from .autofit import autofit_frame
        from .config import PRESETS, apply_preset
        scale = cfg["ocr"].get("scale", getattr(self.ocr, "default_scale", 2.0))
        # どのプリセット (スマホ版 / Switch 版) を基準にしても目印には合うので、全部試して確からしい方を採る
        layouts = [cfg.get("layout")] + [k for k in PRESETS if k != cfg.get("layout")]
        res, best = None, None
        for lay in layouts:
            if lay not in PRESETS or not PRESETS[lay].get("fit"):
                continue
            r = autofit_frame(frame, lay, self.ocr, self.matcher, self.state.nicknames, scale)
            log.info("自動調整 (%s 基準, 確からしさ %.2f): %s", PRESETS[lay]["label"], r.get("quality", 0),
                     " / ".join(r["messages"]))
            if res is None or (r["ok"], r.get("quality", 0)) > (res["ok"], res.get("quality", 0)):
                res, best = r, lay
        if not res or not res["ok"]:
            return res or {"ok": False, "messages": ["基準の配置がありません"]}
        if best != cfg.get("layout"):
            # 別のプリセットに切り替えても、もう片方の画面で自動調整した範囲はそのまま使う
            keep_pv = copy.deepcopy(cfg["preview"]) if cfg.get("preview_fitted") else None
            keep_rg = copy.deepcopy(cfg["regions"]) if cfg.get("regions_fitted") else None
            apply_preset(cfg, best)
            if keep_pv and not res.get("preview"):
                cfg["preview"], cfg["preview_fitted"] = keep_pv, True
            if keep_rg and not res.get("regions"):
                cfg["regions"], cfg["regions_fitted"] = keep_rg, True
        if res.get("preview"):
            cfg["preview"].update(res["preview"])
            cfg["preview_fitted"] = True
            for it in self.marker_db.list():  # マーカーの位置が変わったので、覚えた画像は使えない
                if it["key"] == best:
                    self.marker_db.remove(it["id"])
        if res.get("regions"):
            cfg["regions"] = res["regions"]
            cfg["regions_fitted"] = True  # 自動調整した位置は、別の配置への自動切り替えをしない
        save_config(cfg)
        return res

    def _ocr_rect(self, frame, rect, scale):
        W, H = frame.size
        box = (int(rect["x"] * W), int(rect["y"] * H), int((rect["x"] + rect["w"]) * W), int((rect["y"] + rect["h"]) * H))
        if box[2] - box[0] < 4 or box[3] - box[1] < 4:
            return []
        return self.ocr.recognize(preprocess(frame.crop(box), scale))

    def process_frame(self, frame, cfg):
        if len(self.state.usage.roster()) != getattr(self, "_matcher_roster", -1):
            self.build_matcher(cfg)  # 採用率データを取り直して、使えるポケモンが変わった
        scale = cfg["ocr"].get("scale", getattr(self.ocr, "default_scale", 2.0))
        pv = cfg.get("preview") or {}
        if pv.get("enabled"):
            found, text, how = self.detect_marker(frame, cfg, pv, scale)
            if not found:
                found = self.try_other_layouts(frame, cfg, pv.get("keywords", ["選出"]), scale)  # スマホ版/Switch 版の設定違い
                pv = cfg.get("preview") or {}
                how = "layout" if found else how
            self.state.debug["preview"] = {"text": text, "found": found, "how": how, "time": time.time(),
                                           "layout": cfg.get("layout"), "has_template": self.marker_db.has_key(cfg.get("layout"))}
            if found:
                self.process_preview(frame, cfg, pv, scale)
                return
        self.process_battle(frame, cfg, scale)

    # ---- 選出画面の判定 ----

    @staticmethod
    def marker_text_ok(text, keys):
        """「4匹 選出してください」が読めたか。OCR の誤読に備え、一部が読めていれば良しとする。"""
        t = normalize(text)
        if any(k in t or k in text for k in keys):
            return True
        target = normalize("選出してください")
        return len(t) >= 4 and difflib.SequenceMatcher(None, t, target).find_longest_match(
            0, len(t), 0, len(target)).size >= 4  # 「してください」等、連続 4 文字以上が一致

    @staticmethod
    def white_text(img):
        """白い文字だけを取り出して、白地に黒い文字にする (背景が透けた選出画面の文字を OCR しやすくする)。"""
        a = np.asarray(img.convert("RGB"), dtype=np.int16)
        mask = a.min(axis=2) > 185
        out = np.full(mask.shape, 255, np.uint8)
        out[mask] = 0
        return Image.fromarray(out).convert("RGB")

    def detect_marker(self, frame, cfg, pv, scale):
        """選出画面か判定する。戻り値: (選出画面か, 読めた文字, 判定方法)
        1. 覚えたマーカーの画像と似ているか (速く、文字認識に頼らない)
        2. 文字認識 (そのまま) で「選出」等が読めるか
        3. 白い文字だけを取り出して文字認識
        文字で判定できたときは、そのマーカーの画像を覚える (次回から 1 で判定できる)。"""
        layout = cfg.get("layout") or "custom"
        outer, inner = crop_with_margin(frame, pv["marker"])
        if self.marker_db.has_key(layout):
            _, score = self.marker_db.match(outer, keys={layout})
            if score >= 0.85:
                return True, "", "image"
        if not self.looks_like_select(frame):
            return False, "", "no-panels"  # 相手側の赤い枠が無い → 選出画面ではない (文字認識しない)
        keys = pv.get("keywords", ["選出"])
        text = "".join(self._ocr_rect(frame, pv["marker"], scale))
        how = "ocr"
        if not self.marker_text_ok(text, keys):
            W, H = frame.size
            r = pv["marker"]
            crop = frame.crop((int(r["x"] * W), int(r["y"] * H), int((r["x"] + r["w"]) * W), int((r["y"] + r["h"]) * H)))
            text2 = "".join(self.ocr.recognize(self.white_text(preprocess(crop, scale))))
            if not self.marker_text_ok(text2, keys):
                return False, text or text2, None
            text, how = text2, "ocr-white"
        if not self.marker_db.has_key(layout):
            self.marker_db.add(inner, layout)
            log.info("選出画面のマーカーの画像を覚えました (%s)", layout)
        return True, text, how

    def looks_like_select(self, frame):
        """選出画面らしいか (相手側の赤い枠が縦に並んでいるか)。色だけで調べるので軽い (1 回 20〜40ms)。
        実測: 選出画面 4 枚はすべてあり、対戦画面・メニュー・ボックスはすべてなし。
        同じフレームで何度も呼ばれるので、結果を覚えておく。"""
        if self._select_check[0] is frame:
            return self._select_check[1]
        from .autofit import find_opp_panels
        small = frame.resize((max(1, round(frame.width * 360 / frame.height)), 360), Image.BILINEAR)
        ok = find_opp_panels(small) is not None
        self._select_check = (frame, ok)
        return ok

    def learn_marker(self):
        """設定画面のボタン: 今の画面を選出画面として、マーカーの画像を覚える (文字認識がうまくいかない場合用)。"""
        cfg, frame = self.get_config(), self.state.frame
        if frame is None or not (cfg.get("preview") or {}).get("marker"):
            return False
        layout = cfg.get("layout") or "custom"
        for it in self.marker_db.list():
            if it["key"] == layout:
                self.marker_db.remove(it["id"])
        _, inner = crop_with_margin(frame, cfg["preview"]["marker"])
        self.marker_db.add(inner, layout)
        log.info("選出画面のマーカーの画像を覚えました (手動, %s)", layout)
        return True

    def opp_icons_changed(self, frame, pv, n):
        """選出画面の相手アイコンが、今の対戦で見たものと半分以上違うか (= 別の相手との対戦)。"""
        prev = [self.state.icon_crops.get(f"b{self.battle_no}_{i}") for i in range(n)]
        if not any(p is not None for p in prev) or not pv.get("opp_first"):
            return False
        from .icons import template_feature, window_features
        diff = 0
        for i, p in enumerate(prev):
            if p is None:
                continue
            outer, _ = crop_with_margin(frame, _lerp(pv["opp_first"], pv["opp_last"], i, n))
            if float((window_features(outer) @ template_feature(p)).max()) < 0.8:
                diff += 1
        return diff >= 3

    def try_other_layouts(self, frame, cfg, keys, scale):
        """今の設定 (例: スマホ版) では選出画面の文字が読めないとき、他の画面 (Switch 版) の位置でも読んでみる。
        2 回続けてそちらで読めたら、読み取り範囲をその画面用に切り替える。"""
        from .config import PRESETS, apply_preset
        if not self.looks_like_select(frame):
            return False  # 選出画面ではない (文字認識しない)
        for name, preset in PRESETS.items():
            if name == cfg.get("layout"):
                continue
            text = "".join(self._ocr_rect(frame, preset["preview"]["marker"], scale))
            if self.marker_text_ok(text, keys):
                n = self.layout_votes.get(name, 0) + 1
                self.layout_votes = {name: n}
                if n >= 2:
                    log.info("画面が %s のようなので、読み取り範囲を %s 用に切り替えました", preset["label"], preset["label"])
                    apply_preset(cfg, name)
                    save_config(cfg)
                    self.state.status["layout_switched"] = preset["label"]
                    self.layout_votes = {}
                    return True
                return False
        self.layout_votes = {}
        return False

    def process_preview(self, frame, cfg, pv, scale):
        n = int(pv.get("count", 6))
        now = time.time()
        # 新しい対戦か? (どれか 1 つでも当てはまれば、表示とパーティを入れ替える)
        reason = None
        if now - self.last_preview_seen > 30:
            reason = "しばらくぶりの選出画面"
        elif self.battle_seen:
            reason = "対戦画面のあとの選出画面"
        elif self.opp_icons_changed(frame, pv, n):
            reason = "相手のアイコンが前の対戦と違う"
        if reason:
            log.info("選出画面を検出: 新しい対戦 (%s)", reason)
            self.state.reset()
            self.pending.clear()
            self.battle_no += 1
            self.preview_opp, self.preview_my = [None] * n, [None] * n
            self.preview_my_score = [0.0] * n
            self.my_icon_cache = {}
            self.state.status["battle"] = f"{self.battle_no} 戦目 ({reason})"
            if self.state.history is not None:
                self.state.history.start(cfg.get("layout"))  # 対戦の履歴の記録を始める
            self.result_votes = (None, 0)
        self.battle_seen = False
        self.last_preview_seen = now
        self.state.status["screen"] = "選出画面"

        # 相手: アイコン照合
        thr = float(pv.get("icon_threshold", 0.8))
        for i in range(n):
            outer, inner = crop_with_margin(frame, _lerp(pv["opp_first"], pv["opp_last"], i, n))
            uid = f"b{self.battle_no}_{i}"
            self.state.icon_crops[uid] = inner
            if pv.get("opp_type1_first"):
                self.state.type_crops[uid] = tuple(
                    crop_with_margin(frame, _lerp(pv[f"opp_type{k}_first"], pv[f"opp_type{k}_last"], i, n))
                    for k in (1, 2))
            if uid in self.state.icon_fixed:  # 設定画面で修正済み
                self.preview_opp[i] = self.state.icon_fixed[uid]
                continue
            cur = self.preview_opp[i]
            if cur and not cur.startswith("icon:") and uid not in self.state.icon_guess:
                continue  # 特定済み
            key, score = self.state.icons.match(outer) if self.state.icons else (None, 0.0)
            self.state.debug[f"icon{i}"] = {"match": key, "score": round(score, 3)}
            if key and score >= thr and pv.get("opp_gender_first"):
                g = detect_gender(crop_rect(frame, _lerp(pv["opp_gender_first"], pv["opp_gender_last"], i, n)))
                key = with_gender(key, resolve(key, self.state.usage)["species"], g, self.state.usage)
            if key and score >= thr:
                self.preview_opp[i] = key
                self.state.icon_guess.pop(uid, None)
            elif uid in self.state.icon_guess:
                pass  # 推定済み (毎フレーム推定し直さない)
            else:
                self.preview_opp[i] = self.guess_by_types(frame, pv, i, n, uid) or "icon:" + uid
            if self.preview_opp[i] and not self.preview_opp[i].startswith("icon:"):
                self.state.member_uid[self.preview_opp[i]] = uid  # 設定画面の「修正」用
            g = self.state.icon_guess.get(uid)
            if g:  # 設定画面の「選出画面の読み取り結果」用
                self.state.debug[f"icon{i}"]["guess"] = resolve(g["guess"], self.state.usage)["display"] if g.get("guess") else None
                self.state.debug[f"icon{i}"]["cands"] = len(g.get("cands") or [])
        opp = [m for m in self.preview_opp if m]
        if opp != self.state.parties["opp"]:
            # 手動で名前を付けた分 (icon: → キー) は残す
            merged = [s if (p and p.startswith("icon:") and s and not s.startswith("icon:")) else p
                      for p, s in zip(opp, self.state.parties["opp"] + [None] * n)]
            self.preview_opp = merged
            self.state.set_party("opp", merged)

        # 自分: 名前を OCR
        if pv.get("auto_my_party", True):
            if len(self.preview_my_score) != n:
                self.preview_my_score = [1.0 if m else 0.0 for m in self.preview_my] + [0.0] * (n - len(self.preview_my))
            for i in range(n):
                cur = self.preview_my[i]
                if cur and not cur.startswith("nick:") and self.preview_my_score[i] >= self.MY_SURE:
                    continue  # 特定済み (未登録ニックネームは、登録されたら性別も含めて決め直す)
                texts = self._ocr_rect(frame, _lerp(pv["my_first"], pv["my_last"], i, n), scale)
                text = " ".join(texts)
                sp, score = self.matcher.match(text) if texts else (None, 0)
                self.state.debug[f"my{i}"] = {"text": text, "match": sp}  # 設定画面の「選出画面の読み取り結果」用
                if cur and not cur.startswith("nick:"):
                    # 名前の一部だけ読めたなど、確かさの低い読み取り (「ーフィア」→ リーフィア) は、
                    # より確かに読めたときに置き換える (1 回の読み違いでパーティが決まってしまわないように)
                    if not sp or score <= self.preview_my_score[i]:
                        continue
                    if resolve(sp, self.state.usage)["species"] != resolve(cur, self.state.usage)["species"]:
                        log.info("自分のポケモンを読み直し: %s → %s (%.2f)", resolve(cur, self.state.usage)["display"], sp, score)
                    self.preview_my_score[i] = score
                g = (detect_gender(crop_rect(frame, _lerp(pv["my_gender_first"], pv["my_gender_last"], i, n)))
                     if pv.get("my_gender_first") else None)
                if not sp and texts:
                    nick = self.state.nicknames.match(text)  # 登録済みのニックネーム
                    if nick:
                        nsp = resolve(nick, self.state.usage)["species"]
                        self.preview_my[i] = self.remembered_form(with_gender(nick.split("#")[0], nsp, g, self.state.usage), cfg)
                        self.preview_my_score[i] = 1.0
                        continue
                    if looks_like_name(text):
                        # 未登録のニックネーム → 名前の右の絵を Champions の画像と比べる。はっきり分かれば自動で登録
                        guess, cands = self.my_icon_guess(frame, pv, i, n)
                        if guess:
                            key = with_gender(guess, resolve(guess, self.state.usage)["species"], g, self.state.usage)
                            self.state.nicknames.set(text, key, auto=True)
                            self.preview_my[i] = key
                            self.preview_my_score[i] = 1.0
                            log.info("ニックネーム「%s」を絵から %s と判定して登録", clean_nick(text),
                                     resolve(key, self.state.usage)["display"])
                            continue
                        self.preview_my[i] = "nick:" + clean_nick(text)  # 分からなければ仮表示して、設定画面で選んでもらう
                        self.state.add_unknown_nick(text, "me", cands)
                        continue
                if sp:
                    icon = (crop_with_margin(frame, _lerp(pv["my_icon_first"], pv["my_icon_last"], i, n))[0]
                            if pv.get("my_icon_first") else None)
                    sp = self.remembered_form(with_gender(sp, sp, g, self.state.usage), cfg, icon)
                    self.preview_my_score[i] = score
                self.preview_my[i] = sp
            mine = [m for m in self.preview_my if m]
            if n - 2 <= len(mine) < n:
                # 読めなかった枠は、登録済み (設定画面で入れた分を含む) のパーティから補う。
                # 読めた分だけで上書きして、手で入れたポケモンが消えないように
                have = {resolve(m, self.state.usage)["species"] for m in mine if not m.startswith("nick:")}
                for m in self.state.base_my:
                    if len(mine) >= n:
                        break
                    if m.startswith("nick:"):
                        continue
                    sp_ = resolve(m, self.state.usage)["species"]
                    if sp_ not in have:
                        mine.append(m)
                        have.add(sp_)
            if len(mine) >= n - 2 and mine != self.state.parties["me"]:
                log.info("自分のパーティを登録: %s", "、".join(mine))
                self.state.set_party("me", mine)
                cfg["my_party"] = mine
                save_config(cfg)

    def remembered_form(self, key, cfg, icon=None):
        """自分のポケモンの姿 (シャリタツ等)。
        1. 選出画面の絵が、Champions の画像 (通常色) のどれかとはっきり一致すればその姿 (姿を替えたときも分かる)
        2. はっきりしなければ (色違いなど)、対戦の履歴で直して覚えた姿
        3. どちらも無ければそのまま"""
        sp = (resolve(key, self.state.usage) or {}).get("species")
        remembered = (cfg.get("my_forms") or {}).get(sp)
        if icon is not None:
            # 実測: 通常色は 1 位 0.8 前後・2 位と 0.13 以上の差、色違いは 0.33 前後でほぼ横並び
            decided = self.form_by_image(icon, key, min_score=0.5, margin=0.08)
            if decided:
                return decided
        return remembered or key

    def my_icon_guess(self, frame, pv, i, n):
        """選出画面の自分のポケモンの絵を、Champions の全ポケモンの画像と比べる (色+輪郭。色違いにも強い)。
        戻り値: (はっきり 1 匹に決まればそのキー, 候補の上位)。1 回の対戦で 1 度だけ計算する。"""
        if i in self.my_icon_cache:
            return self.my_icon_cache[i]
        res = (None, [])
        if pv.get("my_icon_first") and self.champ.available():
            crop = crop_rect(frame, _lerp(pv["my_icon_first"], pv["my_icon_last"], i, n))
            scored = [((c + e) / 2, k) for k, c, e in self.champ.rank(crop, self.state.usage.roster())]
            if scored:
                # 実測 (Switch 版・色違い含む): 正解は 2 位に 0.11〜0.39 の差。0.07 以下は決めない
                ok = scored[0][0] >= 0.5 and (len(scored) < 2 or scored[0][0] - scored[1][0] >= 0.10)
                res = (scored[0][1] if ok else None, [k for _, k in scored[:4]])
        self.my_icon_cache[i] = res
        return res

    def champ_key(self, member):
        """パーティの登録 (日本語名やキー) → Champions の画像のキー"""
        info = resolve(member, self.state.usage)
        if not info or not info.get("species"):
            return None
        if info["key"] in self.champ.map:
            return info["key"]
        return next((k for k in self.state.usage.roster()
                     if resolve(k, self.state.usage)["species"] == info["species"] and k in self.champ.map), None)

    def identify_by_champion(self, frame, r):
        """ニックネームで名前が分からないとき、名前の横の顔画像を、パーティのポケモンの Champions の画像と比べる。"""
        if not r.get("portrait") or not self.champ.available():
            return None
        party = self.state.parties.get(r.get("side", "opp"), [])
        if not party or any(m.startswith(("nick:", "icon:")) for m in party):
            # パーティにまだ分からないポケモンがいると、正解が候補に入っていないことがある (それを他と取り違えないよう使わない)
            return None
        keys = {self.champ_key(m) for m in party} - {None}
        if not keys:
            return None
        outer, _ = crop_with_margin(frame, r["portrait"])
        scored = sorted((((c + e) / 2, k) for k, c, e in self.champ.rank(outer, keys)), reverse=True)
        # 実測 (パーティ 6 匹の中から): 正解は 2 位に 0.06〜0.30 の差
        if scored and scored[0][0] >= 0.35 and (len(scored) == 1 or scored[0][0] - scored[1][0] >= 0.05):
            self.last_champ_margin = scored[0][0] - (scored[1][0] if len(scored) > 1 else 0)
            return scored[0][1]
        return None

    def read_types(self, uid):
        """タイプアイコン 2 つを、データ元のタイプアイコン (色と記号の形) と照合する。
        戻り値: タイプのリスト (2 タイプなら [左, 右])。読めなかった方は None (例: [None, "ghost"])。
        1 つも読めなければ None"""
        crops = self.state.type_crops.get(uid)
        if not crops:
            return None

        def is_empty(img):  # 1 タイプのポケモンの左側は何も無い (白い模様が無い)
            a = np.asarray(img.convert("RGB"), dtype=np.int16)
            return (a.min(axis=2) > 200).mean() < 0.03

        types = []
        for outer, inner in ([crops[1]] if is_empty(crops[0][1]) else crops):
            types.append(self.state.type_icons.classify(inner)[0])
        return types if any(types) else None

    def guess_by_types(self, frame, pv, i, n, uid):
        """未登録アイコンを推定する。

        1. 横のタイプアイコンが読めれば、Champions で使えるポケモンを同じタイプに絞る
        2. Champions のポケモン画像があれば、アイコンの絵と比べて候補を順位付けする
           (タイプが読めないときは全ポケモンと色で比べ、はっきり一致したときだけ採用)
        候補がはっきり 1 匹に決まればそのポケモン (推定)、決まらなければ候補だけを出す。
        """
        usage = self.state.usage
        types = self.read_types(uid)
        taken = {resolve(m, usage)["species"] for m in self.preview_opp if m and not m.startswith("icon:")}
        roster, seen = [], set(taken)
        for key in usage.roster():  # 同じ種族はパーティに 1 匹だけ (性別違い等は先頭の 1 つ)
            sp = resolve(key, usage)["species"]
            if sp not in seen:
                seen.add(sp)
                roster.append(key)
        order = {k: j for j, k in enumerate(roster)}
        outer = None
        if frame is not None and pv.get("opp_first"):
            outer = crop_with_margin(frame, _lerp(pv["opp_first"], pv["opp_last"], i, n))[0]
        guess, cands, by = None, [], None
        if types:
            cands, by = [k for k in roster if types_match(types_of(k, usage), types)], "type"
            if len(cands) == 1:
                guess = cands[0]
            elif cands and outer is not None and self.champ.available(cands):
                # 色+輪郭の一致度に、使用率の高さを少しだけ足す (僅差なら使われているポケモンの方が出やすい)
                scored = sorted((((c + e) / 2 + 0.05 * (1 - order[k] / len(roster)), k)
                                 for k, c, e in self.champ.rank(outer, cands)), reverse=True)
                cands = [k for _, k in scored] + [k for k in cands if k not in {k2 for _, k2 in scored}]
                if len(scored) >= 2 and scored[0][0] - scored[1][0] >= 0.05:
                    guess, by = scored[0][1], "type+image"
        elif outer is not None and self.champ.available():
            ranked = self.champ.rank(outer, roster, use_edges=False)  # タイプ未学習: 全ポケモンと色で比べる
            cands, by = [k for k, _, _ in ranked[:5]], "image"
            # 実測: 正解は 2 位に 0.12 以上の差、外れは 0.01〜0.03 の僅差だったので、はっきりした差のときだけ採用
            if ranked and ranked[0][1] >= 0.75 and (len(ranked) < 2 or ranked[0][1] - ranked[1][1] >= 0.12):
                guess = ranked[0][0]
        if not types and not cands:
            return None  # まだ手掛かりが無い (次のフレームでもう一度)
        g = (detect_gender(crop_rect(frame, _lerp(pv["opp_gender_first"], pv["opp_gender_last"], i, n)))
             if frame is not None and pv.get("opp_gender_first") else None)
        if guess:
            guess = self.pick_form_by_image(outer, guess)  # シャリタツのような姿違いのフォルム
            guess = with_gender(guess, resolve(guess, usage)["species"], g, usage)
        self.state.icon_guess[uid] = {"types": types or [], "cands": cands, "guess": guess, "by": by}
        log.info("相手%d: %s → 候補 %s%s", i + 1,
                 "タイプ " + "/".join(type_name_ja(t) if t else "?" for t in types) if types else "見た目",
                 "、".join(resolve(c, usage)["display"] for c in cands[:5]) or "なし",
                 f" → 推定 {resolve(guess, usage)['display']}" if guess else "")
        return guess

    def battle_screen(self, frame, cfg):
        """対戦画面 (名前欄が写っている) か。対戦の後の結果画面・メニュー・ボックス等で、
        たまたま名前欄の位置にあるポケモンの名前を読まないようにする。
        名前欄の地の色 (相手は赤ピンク・自分は青) と白い文字で見る (対戦する場所の背景には左右されない)。"""
        from .autofit import battle_hud_visible
        from .config import PRESETS
        if not cfg.get("battle_check", True):
            return True
        layout = cfg.get("layout")
        scores = {}
        vis = battle_hud_visible(frame, cfg["regions"], layout, last_scores=scores)
        prev_hud = self.state.debug.get("hud") or {}
        self.state.debug["hud"] = {"visible": vis, "scores": scores,
                                   **{k: prev_hud[k] for k in ("names", "names_at") if k in prev_hud}}
        if vis:
            return True
        now = time.time()
        if now < self.hud_hold_until:  # 少し前に名前で対戦画面と確かめた
            return True
        # 名前欄の位置が合っていない (別の機種の配置) だけかもしれないので、ときどき別の配置でも確かめる
        if not cfg.get("regions_fitted") and now - self.last_hud_alt_try >= 3:
            self.last_hud_alt_try = now
            preset = PRESETS.get(layout) or {}
            for regions in [preset.get("regions")] + list(preset.get("regions_alt") or []):
                if regions and regions != cfg["regions"] and battle_hud_visible(frame, regions, layout):
                    return True
        # 色で分からなくても (演出で名前欄が隠れている・機種で色が違う等)、選出画面で分かった両者のパーティの
        # ポケモンの名前が自分側・相手側の両方で読めれば対戦画面 (3 秒に 1 回確かめ、確かめたら数秒はそのまま)
        if now - self.last_hud_name_try >= 3:
            self.last_hud_name_try = now
            if self.names_match_parties(frame, cfg):
                self.hud_hold_until = now + 5
                return True
        return False

    def names_match_parties(self, frame, cfg):
        scale = cfg["ocr"].get("scale", getattr(self.ocr, "default_scale", 2.0))
        usage = self.state.usage
        ok = set()
        why = {}
        for r in cfg["regions"]:
            side = r.get("side", "opp")
            members = self.state.parties.get(side, [])
            party = {resolve(m, usage).get("species") for m in members}
            unknown = any(m.startswith(("icon:", "nick:")) for m in members)  # 選出画面で分からなかった枠がある
            read = self.read_region(frame, r, scale)
            if not read:
                continue
            sp = read[0] if read[1] >= 0.8 else None
            if sp and unknown and sp not in party and read[1] >= 0.88:
                ok.add(side)  # 分からなかった枠のポケモン (はっきり読めたときだけ)
                continue
            if not sp and read[2]:  # 登録済みのニックネーム
                nick = self.state.nick_match(read[3], side)
                sp = resolve(nick, usage).get("species") if nick else None
            if sp in party:
                ok.add(side)
            elif side not in ok:
                why[side] = (f"{read[3] or '(読めず)'}" + (f" → {read[0]} ({read[1]:.2f})" if read[0] else "")
                             + (" はパーティにいない" if sp else " は読み取りが不確か" if read[0] else ""))
        hud = self.state.debug.setdefault("hud", {})
        hud["names"] = "一致" if ok == {"opp", "me"} else "合わない: " + " / ".join(
            f"{'相手' if s_ == 'opp' else '自分'} {why.get(s_, '名前が読めない')}" for s_ in ("opp", "me") if s_ not in ok)
        hud["names_at"] = time.time()
        return ok == {"opp", "me"}

    def process_battle(self, frame, cfg, scale):
        if not self.battle_screen(frame, cfg):
            self.state.status["screen"] = "対戦画面以外"
            self.pending.clear()
            self.pending_nick.clear()
            self.check_result(frame, cfg, scale)
            return
        self.state.status["screen"] = "対戦"
        self.state.status["last_battle_at"] = time.time()  # 対戦の履歴の「記録中」の表示に使う
        W, H = frame.size
        need = max(1, int(cfg.get("confirm_frames", 2)))
        reads = [(r, self.read_region(frame, r, scale)) for r in cfg["regions"]]
        reads = self.check_battle_layout(frame, cfg, scale, reads)
        for r, read in reads:
            if read is None:
                continue
            species, score, texts, text = read
            species, score = self.fit_to_party(r.get("side", "opp"), species, score, texts)
            hint, via = None, "name"
            if not species and texts and looks_like_name(text):
                # ポケモン名ではない = ニックネーム。登録済みならそれ、無ければ顔画像で判定
                hint, via = self.state.nick_match(text, r.get("side", "opp")), "nickname"
                if not hint:
                    hint, via = self.identify_by_portrait(frame, r), "portrait"
                if not hint:
                    hint, via = self.identify_by_champion(frame, r), "image"
                    if hint and r.get("side") == "me" and self.last_champ_margin >= 0.10:
                        self.state.nicknames.set(text, hint, auto=True)  # はっきりしていれば自分のニックネームとして覚える
                if hint:
                    info = resolve(hint, self.state.usage)
                    species, score = info["species"], 0.9
                else:
                    self.pending_nick[r["id"]] = self.pending_nick.get(r["id"], 0) + 1
                    if self.pending_nick[r["id"]] >= need:  # 続けて読めた名前だけ未登録として出す
                        self.state.add_unknown_nick(text, r.get("side", "opp"))
            self.state.debug[r["id"]] = {"text": text, "match": species, "score": round(score, 2),
                                         "via": via if species else ("unknown" if hint is None and texts else None)}
            if not species:
                self.pending.pop(r["id"], None)
                continue
            self.pending_nick.pop(r["id"], None)
            self.battle_seen = True  # 対戦画面でポケモンを読み取った
            prev, count = self.pending.get(r["id"], (None, 0))
            count = count + 1 if prev == species else 1
            self.pending[r["id"]] = (species, count)
            current = self.state.slots.get(r["id"])
            if count >= need:
                # 性別でデータが違うポケモン (イエッサン等) は、名前の横の ♀/♂ でどちらか決める
                gender = detect_gender(crop_rect(frame, r["gender"])) if r.get("gender") else None
                base = hint if hint and resolve(hint, self.state.usage).get("has_data") else species
                # 名前欄にはフォルムが出ない (ロトム・シャリタツ等)。選出画面のパーティで分かっていればそのフォルム、
                # 分からなければ (途中から起動した等) 顔画像を Champions の画像と比べて決める
                pf = self.party_form(r.get("side", "opp"), species)
                if pf:
                    base = pf
                elif r.get("portrait") and not hint:
                    base = self.pick_form_by_image(crop_with_margin(frame, r["portrait"])[0], base)
                ident = with_gender(base.split("#")[0], species, gender, self.state.usage)  # 性別 (データ違い・見た目違い)
                gkey = ident if ident != species else None
                changed = current is None or current["species"] != species
                regender = (not changed and gkey and current["ident"] != gkey and not is_mega(current["ident"]))
                if changed or regender:
                    log.info("%s: %s%s (%.2f) ← %r", r["id"], species, f" [{gender}]" if gkey else "", score, text)
                    self.state.set_slot(r["id"], ident=ident, side=r.get("side", "opp"), source="auto",
                                        specific=bool(gkey))
                    if r.get("side", "opp") == "opp":
                        self.assign_seen_to_icon(ident)
                if via in ("name", "nickname") and r.get("portrait"):
                    self.learn_base_portrait(frame, r, gkey or species)
            if r.get("portrait"):
                self.check_mega(frame, r, cfg)

    def assign_seen_to_icon(self, key):
        """対戦画面に出てきた相手のポケモンが、選出画面の未登録アイコン (?) のどれかを決めて覚える。
        (未登録が 1 つだけなら set_slot で決まる。2 つ以上のときは、タイプが合うもの・絵が一番似ているもの)"""
        st, usage = self.state, self.state.usage
        info = resolve(key, usage)
        key = info["key"]  # 日本語名 → 採用率データのキー (Champions の画像もこのキー)
        party = list(st.parties["opp"])
        if any(resolve(m, usage)["species"] == info["species"] for m in party if not m.startswith("icon:")):
            return
        uids = [m[5:] for m in party if m.startswith("icon:")]
        if len(uids) < 2:
            return
        types = types_of(key, usage)
        uids = [u for u in uids if not (st.icon_guess.get(u) or {}).get("types")
                or types_match(types, st.icon_guess[u]["types"])]
        if len(uids) == 1:
            st.label_icon(uids[0], key)
            log.info("対戦に出てきた %s を、タイプの合う未登録アイコンとして登録", info["display"])
            return
        if not uids or not self.champ.available([key]):
            return
        scored = []
        for u in uids:
            crop = st.icon_crops.get(u)
            ranked = self.champ.rank(crop, [key]) if crop is not None else []
            if ranked:
                scored.append(((ranked[0][1] + ranked[0][2]) / 2, u))
        scored.sort(reverse=True)
        if scored and (len(scored) < 2 or scored[0][0] - scored[1][0] >= 0.05):
            st.label_icon(scored[0][1], key)
            log.info("対戦に出てきた %s を、絵の似ている未登録アイコンとして登録 (%.2f)", info["display"], scored[0][0])

    RESULT_REGIONS = {"me": {"x": 0.05, "y": 0.5, "w": 0.43, "h": 0.3},   # 結果画面の左半分 (自分) の「WIN」「LOSE」
                      "opp": {"x": 0.55, "y": 0.5, "w": 0.43, "h": 0.3}}  # 右半分 (相手)

    @staticmethod
    def is_lose(text):
        """「LOSE」と読めたか (光る文字なので「LLOSE」「Lose.」のように崩れることがある)"""
        t = re.sub(r"[^A-Z]", "", text.upper())
        return "LOS" in t or "OSE" in t or difflib.SequenceMatcher(None, t, "LOSE").ratio() >= 0.75

    def check_result(self, frame, cfg, scale):
        """対戦後の結果画面で勝ち負けを読む。左が自分・右が相手で、負けた側に大きく「LOSE」と出る。
        (実測: 「LOSE」は毎回はっきり読めるが「WIN」は崩れやすいので、「LOSE」と読めた側を負けとする)
        記録中の対戦があり、対戦画面を見た後で、まだ結果が無いときだけ読む。2 回続けて同じなら記録。"""
        hist = self.state.history
        if hist is None or hist.current is None or hist.current.get("result") or hist.current.get("result_fixed") \
                or not self.battle_seen:
            return
        regions = (cfg.get("result_regions") or self.RESULT_REGIONS)
        W, H = frame.size
        # 文字を読む大きさ: RapidOCR は高さ 48px で十分だが、Windows の文字認識は小さいと読めないので大きめに
        th = 48 if getattr(self.ocr, "default_scale", 2.0) <= 1 else 120
        lose, texts, gold, ribbon = {}, {}, {}, {}
        for side in ("me", "opp"):
            r = regions[side]
            crop = frame.crop((int(r["x"] * W), int(r["y"] * H), int((r["x"] + r["w"]) * W), int((r["y"] + r["h"]) * H)))
            gold[side] = self.gold_ratio(crop)
            ribbon[side] = self.win_ribbon(crop)
            crop = crop.resize((max(1, round(crop.width * th / crop.height)), th), Image.BILINEAR)
            texts[side] = " ".join(self.ocr.recognize(crop))
            lose[side] = self.is_lose(texts[side])
        result = "win" if lose["opp"] and not lose["me"] else "lose" if lose["me"] and not lose["opp"] else None
        how = "文字"
        # 結果画面の文字は「WIN」「LOSE」だけ。日本語が読めたら (「たたかう」等のコマンド・メッセージ) 結果画面ではない
        japanese = any(re.search(r"[ぁ-んァ-ヶ一-龯]", texts[s_]) for s_ in ("me", "opp"))
        if japanese:
            result = None
        elif result is None:
            # 文字が読めなかったら色で: 「WIN」の側は文字と麦の穂の飾りが金色 (実測: 勝った側 約 10%、負けた側 2% 以下。
            # 対戦画面・選出画面・メニュー等は、片側だけがこれほど金色になることは無かった)
            # 金色だけだと黄色いポケモン (色違いのヘイラッシャ等) を見てしまうので、「WIN」の下の赤いリボンも要る
            if gold["me"] >= 0.07 and gold["opp"] <= gold["me"] / 3 and ribbon["me"]:
                result, how = "win", "色"
            elif gold["opp"] >= 0.07 and gold["me"] <= gold["opp"] / 3 and ribbon["opp"]:
                result, how = "lose", "色"
        prev, n = getattr(self, "result_votes", (None, 0))
        n = n + 1 if result and result == prev else (1 if result else 0)
        self.result_votes = (result, n)
        need = 2 if how == "文字" else 3  # 色だけで決めるときは、より多く続けて同じなら
        if result and n >= need and hist.set_result(result):
            log.info("対戦結果: %s (%sで判定。自分 %r 金色 %.0f%% / 相手 %r 金色 %.0f%%)", "勝ち" if result == "win" else "負け",
                     how, texts["me"], gold["me"] * 100, texts["opp"], gold["opp"] * 100)
            self.state.status["last_result"] = "勝ち" if result == "win" else "負け"

    @staticmethod
    def win_ribbon(img):
        """結果画面の「WIN」の下の赤いリボンがあるか: 赤い画素が 3% 以上あり、金色の画素より下にある
        (実測: 勝った側 4.6〜9.2%、対戦画面・選出画面は 1.5% 以下)"""
        a = np.asarray(img.convert("RGB"), dtype=np.int16)
        if not a.size:
            return False
        r, g, b = a[..., 0], a[..., 1], a[..., 2]
        red = (r > 170) & (g < 70) & (b < 80)
        gold = (r > 200) & (g > 170) & (b < 110) & (r - b > 110)
        if red.mean() < 0.03 or not gold.any():
            return False
        ys = np.arange(a.shape[0])[:, None]
        return float((ys * red).sum() / red.sum()) > float((ys * gold).sum() / gold.sum())

    @staticmethod
    def gold_ratio(img):
        """金色 (結果画面の「WIN」の文字・麦の穂) の画素の割合"""
        a = np.asarray(img.convert("RGB"), dtype=np.int16)
        r, g, b = a[..., 0], a[..., 1], a[..., 2]
        return float(((r > 200) & (g > 170) & (b < 110) & (r - b > 110)).mean()) if a.size else 0.0

    def form_by_image(self, crop, key, min_score=0.0, margin=0.03):
        """姿の違うフォルムが Champions で使えるポケモン (シャリタツ等) の姿を、絵で決める。決まらなければ None"""
        usage = self.state.usage
        species = (resolve(key, usage) or {}).get("species")
        if not species or crop is None:
            return None
        forms = list(dict.fromkeys(k for k in usage.roster() if resolve(k, usage).get("species") == species))
        if len(forms) < 2 or any(k.endswith(("-F", "-M")) for k in forms):
            return None
        avail = self.champ.available(forms)
        if len(avail) < 2:
            return None
        ranked = sorted((((c + e) / 2), k) for k, c, e in self.champ.rank(crop, avail))[::-1]
        if len(ranked) >= 2 and ranked[0][0] >= min_score and ranked[0][0] - ranked[1][0] >= margin:
            return ranked[0][1]
        return None

    def pick_form_by_image(self, crop, key):
        """姿の違うフォルムが Champions で使えるポケモン (シャリタツ等) は、絵を Champions の画像と比べてフォルムを決める。
        性別で違うもの (イエッサン等) は ♀/♂ マークで決めるので対象外。決まらなければ key のまま。"""
        decided = self.form_by_image(crop, key)
        if decided and decided != (resolve(key, self.state.usage) or {}).get("key"):
            log.info("%s の姿を絵で判定: %s", resolve(key, self.state.usage).get("species"),
                     resolve(decided, self.state.usage)["display"])
        return decided or key

    def party_form(self, side, species):
        """パーティ (選出画面) の中の、この種族のポケモンの登録 (フォルム・性別つき。例: Rotom-Wash)。無ければ None"""
        if not species:
            return None
        usage = self.state.usage
        for m in self.state.parties.get(side) or []:
            if not m.startswith(("icon:", "nick:")) and resolve(m, usage).get("species") == species \
                    and not is_mega(resolve(m, usage).get("key") or ""):
                return m
        return None

    def fit_to_party(self, side, species, score, texts):
        """対戦画面で読んだ名前を、選出画面で分かったパーティに合わせる (カードにパーティ以外のポケモンを出さない)。

        - 読めたポケモンがパーティにいればそのまま
        - いなければ、読めた文字にいちばん近いパーティのポケモン (「プレンアルマ」→ グレンアルマ)
        - パーティにまだ分からない枠 (相手の「?」・推定、自分のニックネーム) があるときだけ、
          はっきり読めた (0.95 以上) パーティ外のポケモンを認める (その枠のポケモンのはず)
        - それ以外は読まなかったことにする
        パーティが分からない (選出画面を見ていない) ときは何もしない。"""
        usage = self.state.usage
        party = self.state.parties.get(side) or []
        if len(party) < 3:
            return species, score
        guessed = set()
        if side == "opp":
            guessed = {resolve(g["guess"], usage).get("species") for g in self.state.icon_guess.values() if g.get("guess")}
        known = {resolve(m, usage).get("species") for m in party if not m.startswith(("icon:", "nick:"))} - {None}
        if species and species in known:
            return species, score
        text = " / ".join(texts or [])
        if not species and text:
            if self.state.nick_match(text, side):
                return species, score  # 登録済みのニックネーム → いつもの処理に任せる
            k = nick_key(text)
            for m in party:  # まだ何のポケモンか分からない自分のニックネーム
                if m.startswith("nick:") and difflib.SequenceMatcher(None, k, nick_key(m[5:])).ratio() >= 0.7:
                    return species, score
        best, best_r = None, 0.0
        for t in texts or []:
            nt = normalize(t)
            if len(nt) < 2:
                continue
            for sp in known:
                ns = normalize(sp)
                r = max(difflib.SequenceMatcher(None, nt, ns).ratio(),
                        difflib.SequenceMatcher(None, loose(nt), loose(ns)).ratio() * 0.97)
                if r > best_r:
                    best, best_r = sp, r
        if best and best_r >= 0.6 and not (species and score >= 0.95 and best_r < 0.8):
            return best, max(0.85, min(score, 0.9))
        unsettled = any(m.startswith(("icon:", "nick:")) for m in party) or bool(guessed & known)
        if species and unsettled and score >= 0.95:
            return species, score
        if species:
            log.info("%s側: パーティにいない %s を読んだので無視 (%r)", "相手" if side == "opp" else "自分", species, text)
        return None, 0.0

    def read_region(self, frame, r, scale):
        """対戦画面の名前欄を読む。戻り値: (種族 or None, スコア, 読めた文字列のリスト, つないだ文字列) / 範囲が小さすぎれば None"""
        W, H = frame.size
        box = (int(r["x"] * W), int(r["y"] * H), int((r["x"] + r["w"]) * W), int((r["y"] + r["h"]) * H))
        if box[2] - box[0] < 4 or box[3] - box[1] < 4:
            return None
        crop = preprocess(frame.crop(box), scale)
        texts = self.ocr.recognize(crop)
        species, score, text = None, 0.0, " / ".join(texts)
        for t in texts:
            sp, sc = self.matcher.match(t)
            if sp and sc > score:
                species, score = sp, sc
        if not species and not (texts and self.state.nick_match(text, r.get("side", "opp"))):
            # 読めなかったら、白い文字だけを取り出してもう一度 (選出画面の文字で効果があった方法)
            texts2 = self.ocr.recognize(self.white_text(crop))
            for t in texts2:
                sp, sc = self.matcher.match(t)
                if sp and sc > score:
                    species, score = sp, sc
            if species or (texts2 and not texts):
                texts, text = texts2, " / ".join(texts2)
        return species, score, texts, text

    @staticmethod
    def _strong(reads):
        """はっきり読めた名前欄の数 (ポケモン名 or 登録済みニックネーム)"""
        return sum(1 for _, rd in reads if rd and rd[0] and rd[1] >= 0.85)

    def check_battle_layout(self, frame, cfg, scale, reads):
        """対戦画面の名前が読めない欄があるとき、同じ画面 (スマホ版) の別の配置でも読んでみる。
        機種によって画面の端の余白が違い、名前欄の位置がずれるため。2 回続けて別の配置の方が多く読めたら切り替える。"""
        from .config import PRESETS
        preset = PRESETS.get(cfg.get("layout")) or {}
        sets = [preset.get("regions")] + list(preset.get("regions_alt") or [])
        sets = [s for s in sets if s and [(r["x"], r["y"]) for r in s] != [(r["x"], r["y"]) for r in cfg["regions"]]]
        if cfg.get("regions_fitted"):
            return reads  # 設定画面で自動調整した位置を使う
        strong = self._strong(reads)
        now = time.time()
        if not sets or strong >= len(reads) or now - self.last_layout_try < 5:  # 全部読めていれば試さない (5 秒に 1 回まで)
            return reads
        self.last_layout_try = now
        for j, regions in enumerate(sets):
            alt = [(r, self.read_region(frame, r, scale)) for r in regions]
            if self._strong(alt) > strong:
                n = self.region_votes.get(j, 0) + 1
                self.region_votes = {j: n}
                if n >= 2:
                    log.info("対戦画面の名前欄の位置を切り替えました (%d → %d 個読めた)", strong, self._strong(alt))
                    cfg["regions"] = copy.deepcopy(regions)
                    save_config(cfg)
                    self.state.status["layout_switched"] = "対戦画面の名前欄の位置"
                    self.region_votes = {}
                    return alt
                return reads
        self.region_votes = {}
        return reads

    def check_mega(self, frame, r, cfg):
        """顔画像が、そのポケモンの「通常」の見た目から変わったらメガシンカと判断する。

        - 初めて場に出た種族の顔画像を「通常」として覚える (メガシンカは場に出た後なので最初は通常の姿)
        - 覚えた見た目と違う状態が数フレーム続き、その種族にメガシンカがあればメガシンカと判断
        - メガシンカ先が複数 (リザードン X/Y 等) なら、覚えたメガの見た目 → 無ければ Champions の画像で近い方
        """
        slot = self.state.slots.get(r["id"])
        if not slot or not slot.get("species"):
            return
        species = slot["species"]
        forms = mega_forms_of(resolve(slot["ident"], self.state.usage).get("key") or slot["ident"])
        if not forms:
            return  # メガシンカしないポケモンは判定不要 (負荷もかけない)
        if is_mega(slot["ident"]):
            return  # メガシンカは戻らない
        outer, inner = crop_with_margin(frame, r["portrait"])
        thr = float(cfg.get("preview", {}).get("icon_threshold", 0.8))
        key, score = self.portraits.match(outer, keys={species, *forms})
        side = r.get("side", "opp")
        if not self._has_portrait(species, side):
            # 「通常」の見た目を覚えるのは、選出画面から見ている対戦で、場に出た直後だけ
            # (途中から起動した場合、すでにメガシンカ後の姿を通常と誤って覚えてしまうため)
            just_entered = time.time() - slot["updated"] < 5
            watched = time.time() - self.last_preview_seen < 20 * 60
            if just_entered and watched and (key is None or score < float(cfg.get("preview", {}).get("icon_threshold", 0.8))):
                if self.add_portrait(inner, species, side):
                    log.info("顔画像を記憶: %s (通常)", species)
            if key is None:
                return
        self.state.debug.setdefault(r["id"], {})["portrait"] = {"match": key, "score": round(score, 3)}
        if self.state.mega_used.get(side) and self.state.mega_used[side] != species:
            return  # メガシンカは 1 回の対戦で 1 人 1 匹まで (もう別のポケモンがメガシンカしている)
        if score >= thr:
            cand = key if key != species else None  # 覚えた見た目 (通常 / メガシンカ後) と一致
            if cand and len(forms) > 1:
                # X/Y があるものは、覚えた見た目より形を優先 (以前に色違いで取り違えて覚えた見た目を直す)
                shape = self.pick_mega_by_shape(outer, forms)
                if shape and shape != cand:
                    log.info("%s: 覚えたメガシンカの見た目 (%s) より形が近い %s にする", r["id"], cand, shape)
                    self.forget_portrait(cand, side)
                    cand = shape
        else:
            # 覚えた「通常」の見た目と違う。状態異常のマーク・選択中の光・技のエフェクトでも変わるので、
            # Champions の画像で「通常の姿」と「メガシンカ後の姿」のどちらに近いかを確かめる
            cand = self.mega_by_champion(outer, species, forms)
        prev, n = self.portrait_pending.get(r["id"], (None, 0))
        n = n + 1 if cand == prev else 1
        self.portrait_pending[r["id"]] = (cand, n)
        if cand and n >= 4:
            log.info("%s: メガシンカを検出 → %s (一致度 %.2f)", r["id"], cand, score)
            if score < thr:
                self.add_portrait(inner, cand, side)  # 画像で確かめたメガシンカ後の見た目を覚える
            self.state.mega_used[side] = species
            self.state.set_form(r["id"], cand)

    def mega_by_champion(self, outer, species, forms):
        """顔画像が、通常の姿よりメガシンカ後の姿 (Champions の画像) に近ければ、そのメガシンカ先。
        実測: 本物のメガシンカは メガ 0.47 / 通常 0.41、通常の姿は (Zz マーク・光を重ねても) 通常が 0.04〜0.16 上回った。
        画像が無ければメガシンカとは判断しない (以前は「見た目が変わった」だけで判断して誤検出していた)。"""
        base = self.champ_key(species)
        megas = [f for f in forms if self.champ.path(f)]
        if not base or not self.champ.path(base) or not megas:
            return None
        scored = {k: (c + e) / 2 for k, c, e in self.champ.rank(outer, [base, *megas])}
        best = max(megas, key=lambda k: scored.get(k, -1))
        if scored.get(best, -1) - scored.get(base, -1) < 0.04:
            return None
        return self.pick_mega_by_shape(outer, megas) or best

    def pick_mega_by_shape(self, outer, megas):
        """メガシンカ先が複数 (リザードン X/Y 等) なら、形 (シルエット) で選ぶ。
        色違いは色が通常と違うので、色で比べると取り違える (色違いのリザードン Y は黒いので、黒い X に近く見える)。
        形の差がはっきりしなければ None"""
        megas = [f for f in megas if self.champ.path(f)]
        if len(megas) < 2:
            return None
        ranked = self.champ.shape_rank(outer, megas)
        if len(ranked) >= 2 and ranked[0][1] - ranked[1][1] >= 0.05:
            return ranked[0][0]
        return None

    def identify_by_portrait(self, frame, r):
        """ニックネームで名前が分からないとき、名前の横の顔画像を覚えた顔と照合する。
        選出画面で相手 (自分) のパーティが分かっていれば、その中から選ぶ。"""
        if not r.get("portrait") or not self.portraits.items:
            return None
        party = [resolve(m, self.state.usage) for m in self.state.parties.get(r.get("side", "opp"), [])]
        cands = {p["species"] for p in party if p.get("species")}
        keys = None
        if cands:
            keys = {it["key"] for it in self.portraits.list()
                    if (resolve(it["key"], self.state.usage) or {}).get("species") in cands}
            if not keys:
                return None
        outer, _ = crop_with_margin(frame, r["portrait"])
        key, score = self.portraits.match(outer, keys=keys)
        thr = float(self.get_config().get("preview", {}).get("icon_threshold", 0.8))
        return key if key and score >= thr else None

    PORTRAIT_MAX = 1  # 1 匹・片側あたりの顔画像の数 (相手側はピンク、自分側は青の背景で見た目が違うので側ごとに 1 枚)

    def _portrait_side(self, it):
        """顔画像がどちら側のものか。記録が無い (以前の版の) ものは背景の色で決める (相手側はピンク・自分側は青紫)"""
        if it.get("side"):
            return it["side"]
        p = self.portraits.image_path(it["id"])
        if p is None:
            return None
        a = np.asarray(Image.open(p).convert("RGB"), dtype=np.float32)
        colored = a[(a.max(axis=2) - a.min(axis=2)) > 60]  # 色の濃い所 (ほとんどが背景のピンク / 青紫)
        if not len(colored):
            return None
        r, _, b = np.median(colored, axis=0)
        return "opp" if r > b else "me"

    def _has_portrait(self, key, side):
        g = self._portrait_group(key)
        return any(self._portrait_group(it["key"]) == g and self._portrait_side(it) == side
                   for it in self.portraits.list())

    def _portrait_group(self, key):
        """同じポケモンの顔画像をまとめるキー (日本語名・採用率データのキーなど、呼び方の違いをそろえる)"""
        info = resolve(key, self.state.usage) or {}
        if not info.get("species"):
            return key
        if is_mega(info.get("key") or ""):
            return info["key"]  # メガシンカ後は別の見た目
        female = key.endswith("#F") or (info.get("key") or "").endswith("-F") or "♀" in (info.get("display") or "")
        return info["species"] + ("♀" if female else "")  # オス・メスで見た目が違うポケモンは別

    def forget_portrait(self, key, side):
        """間違えて覚えた顔画像を消す"""
        g = self._portrait_group(key)
        for it in self.portraits.list():
            if self._portrait_group(it["key"]) == g and self._portrait_side(it) == side:
                self.portraits.remove(it["id"])

    def add_portrait(self, inner, key, side, force=False):
        """顔画像を覚える。同じポケモン・同じ側でほとんど同じ画像があれば覚えない。
        1 匹・片側 PORTRAIT_MAX 枚まで (force: 手動で選んだとき。いちばん古いものと入れ替える)。"""
        g = self._portrait_group(key)
        same = [it["id"] for it in self.portraits.list()
                if self._portrait_group(it["key"]) == g and self._portrait_side(it) == side]
        if self.portraits.find_duplicate(inner, same):
            return False
        if len(same) >= self.PORTRAIT_MAX:
            if not force:
                return False
            self.portraits.remove(same[0])
        self.portraits.add(inner, key, side=side)
        return True

    def learn_base_portrait(self, frame, r, key):
        """名前で分かったポケモンの顔画像を覚える (ニックネームのときに顔で判定するため)。
        メガシンカするポケモンは check_mega が「通常の姿」を慎重に覚えるのでここでは扱わない。
        相手側・自分側それぞれ 1 枚 (背景の色が違うため)。"""
        species = resolve(key, self.state.usage)["species"]
        if not species or mega_forms(species):
            return
        outer, inner = crop_with_margin(frame, r["portrait"])
        g = self._portrait_group(key)
        keys = {it["key"] for it in self.portraits.list() if self._portrait_group(it["key"]) == g}
        if keys and self.portraits.match(outer, keys=keys)[1] >= 0.9:
            return  # 覚えた顔で見分けられている
        if self.add_portrait(inner, key, r.get("side", "opp")):
            log.info("顔画像を記憶: %s", key)

    def learn_portrait(self, region_id, key):
        """手動でフォルムを選んだとき、そのときの顔画像をそのフォルムの見た目として覚える。"""
        r = next((x for x in self.get_config()["regions"] if x["id"] == region_id), None)
        frame = self.state.frame
        info = resolve(key, self.state.usage) if key else None
        if not r or not r.get("portrait") or frame is None or not info or not info.get("species"):
            return False
        label = info["key"] if (is_mega(info["key"]) or not mega_forms(info["species"])) else info["species"]
        _, inner = crop_with_margin(frame, r["portrait"])
        if self.add_portrait(inner, label, r.get("side", "opp"), force=True):
            log.info("顔画像を記憶 (手動): %s", label)
        return True

def types_match(actual, read):
    """ポケモンのタイプ actual が、選出画面で読んだタイプ read (読めなかった方は None) と合うか"""
    if not actual or not read or len(actual) != len(read):
        return False
    return all(r is None or a == r for a, r in zip(actual, read))


def _ema(prev, value, k=0.2):
    return round(value if prev is None else prev * (1 - k) + value * k, 1)


def _lerp(a, b, i, n):
    t = i / (n - 1) if n > 1 else 0
    return {k: a[k] + (b[k] - a[k]) * t for k in ("x", "y", "w", "h")}
