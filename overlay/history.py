"""対戦の履歴 (パーティ・出てきたポケモン・メガシンカ・勝ち負け) の記録と集計。

- 選出画面で新しい対戦と判断したら記録を始め、対戦中は画面の状態 (パーティ・場のポケモン・メガシンカ) を写し取る
- 対戦後の結果画面の「WIN」「LOSE」で勝ち負けを記録する
- 記録は data/history.json (PC の中だけ。外部には送らない)
"""
import datetime
import json
import re
import threading
import time
import uuid
from collections import defaultdict
from pathlib import Path

from .names import is_mega, mega_forms, mega_forms_of, resolve

HISTORY_PATH = Path(__file__).resolve().parent.parent / "data" / "history.json"


def _base_key(key, usage):
    """集計用のキー: メガシンカ前の姿、性別で見た目だけ違うもの (#F) はまとめる"""
    info = resolve(key, usage) or {}
    k = info.get("key") or key
    if "#" in k or is_mega(k):
        # 見た目だけの性別違い (ガブリアス#F) やメガシンカ後 → 採用率データの元のポケモン (無ければ名前から)
        entry = usage.find_by_species(info.get("species")) if info.get("species") else None
        k = entry["key"] if entry else re.sub(r"-(?:[MF]-)?Mega(?:-.*)?$", "", k.split("#")[0])
    return k


def _species(key, usage=None):
    return (resolve(key, usage) or {}).get("species")


def _vague(k):
    """姿 (フォルム) の分からないキー (「シャリタツ」のように日本語名のまま残ったもの)"""
    return not k.isascii()


def _sharpen(keys, others, usage=None):
    """パーティのキーのうち姿の分からないもの (シャリタツ) を、同じ種族で姿の分かるキー
    (対戦画面で読めた Tatsugiri-Droopy など) に置き換える"""
    out = []
    for k in keys:
        if _vague(k):
            sp = _species(k, usage)
            k = next((o for o in others if o and not _vague(o) and sp and _species(o, usage) == sp), k)
        out.append(k)
    return out


def _align_to_party(rec, side, usage=None):
    """選出・メガシンカの記録のキーを、パーティの同じ種族のキーにそろえる。
    (パーティと対戦画面とで姿の読み取りが違っても (シャリタツ / シャリタツ(たれたすがた) など)、
    同じポケモンとして扱う。パーティの表示と同じく種族で見る) 変わったら True"""
    party = rec.get(side) or []
    sharp = _sharpen(party, list(rec["seen"][side]) + [(rec.get("mega") or {}).get(side)], usage)
    changed = sharp != party
    if changed:
        rec[side] = party = sharp
    by_species = {}
    for k in party:
        by_species.setdefault(_species(k, usage), k)
    by_species.pop(None, None)
    seen = []
    for k in rec["seen"][side]:
        k2 = by_species.get(_species(k, usage), k)
        if k2 not in seen:
            seen.append(k2)
    if seen != rec["seen"][side]:
        rec["seen"][side] = seen
        changed = True
    mk = (rec.get("mega") or {}).get(side)
    if mk and by_species.get(_species(mk, usage), mk) != mk:
        rec["mega"][side] = by_species[_species(mk, usage)]
        changed = True
    return changed


class History:
    MAX_PICK = 4  # ダブルバトルの選出は 4 匹
    PARTY_SIZE = 6
    def __init__(self, path: Path = HISTORY_PATH):
        self.path = path
        self.lock = threading.Lock()
        self.records = []
        self.current = None  # いま記録中の対戦 (records の中の 1 つ)
        self._dirty_at = 0.0
        if path.exists():
            try:
                self.records = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self.records = []
        for rec in self.records:  # 前の版で記録した、パーティと姿の違う選出もそろえる
            try:
                for side in ("me", "opp"):
                    _align_to_party(rec, side)
            except (KeyError, TypeError, AttributeError):
                pass

    # ---- 記録 ----

    def start(self, layout=None):
        """新しい対戦を始める (選出画面で新しい対戦と判断したとき)"""
        with self.lock:
            self._drop_empty_current()
            rec = {"id": uuid.uuid4().hex[:10], "started_at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"),
                   "layout": layout, "me": [], "opp": [], "opp_guess": [], "seen": {"me": [], "opp": []},
                   "mega": {"me": None, "opp": None}, "mega_form": {"me": None, "opp": None}, "result": None}
            self.records.append(rec)
            self.current = rec
            self._save()
            return rec

    def _drop_empty_current(self):
        """対戦が始まらなかった記録 (選出画面だけで終わった・同じ対戦の選出画面を 2 回数えた等) は残さない"""
        c = self.current
        if c and c in self.records and not c["seen"]["me"] and not c["seen"]["opp"] and not c["result"]:
            self.records.remove(c)

    def sync(self, state):
        """対戦中の画面の状態を、記録中の対戦に写す (認識ループから毎フレーム呼ぶ)"""
        rec = self.current
        if rec is None or rec["result"]:
            return
        with state.lock:
            parties = {s: list(state.parties.get(s) or []) for s in ("me", "opp")}
            seen = [(s["side"], s["ident"]) for s in state.slots.values()]
            guessed = {g["guess"] for g in state.icon_guess.values() if g.get("guess")}
        usage = state.usage
        changed = False
        with self.lock:
            for side in ("me", "opp"):
                members = [m for m in parties[side] if not m.startswith(("icon:", "nick:"))]
                keys = [_base_key(m, usage) for m in members]
                keys = _sharpen(keys, rec["seen"][side] + [_base_key(i, usage) for s_, i in seen if s_ == side], usage)
                if keys != rec[side]:
                    rec[side] = keys
                    changed = True
                for m in members:
                    mk = (resolve(m, usage) or {}).get("key") or ""
                    if is_mega(mk) and (rec["mega"][side], rec.setdefault("mega_form", {}).get(side)) != (_base_key(m, usage), mk):
                        rec["mega"][side], rec["mega_form"][side] = _base_key(m, usage), mk  # メガシンカ後の姿も覚える
                        changed = True
            guess = [_base_key(m, usage) in {_base_key(g, usage) for g in guessed} for m in parties["opp"]
                     if not m.startswith(("icon:", "nick:"))]
            if guess != rec.get("opp_guess"):
                rec["opp_guess"] = guess
                changed = True
            for side, ident in seen:
                k = _base_key(ident, usage)
                sp = _species(k, usage)
                k = next((m for m in rec[side] if sp and _species(m, usage) == sp), k)  # パーティと同じキーに
                if k not in rec["seen"][side]:
                    rec["seen"][side].append(k)
                    changed = True
                mk = (resolve(ident, usage) or {}).get("key") or ""
                if is_mega(mk) and (rec["mega"][side], rec.setdefault("mega_form", {}).get(side)) != (k, mk):
                    rec["mega"][side], rec["mega_form"][side] = k, mk
                    changed = True
            for side in ("me", "opp"):
                changed |= _align_to_party(rec, side, usage)
            if changed:
                self._dirty_at = self._dirty_at or time.time()
            if self._dirty_at and time.time() - self._dirty_at > 2:  # 書き込みはまとめて (2 秒に 1 回まで)
                self._save()

    def set_result(self, result):
        """勝ち負けを記録する (結果画面で判定したとき)。result: "win" / "lose" """
        with self.lock:
            if self.current is None or self.current["result"] or self.current.get("result_fixed"):
                return False
            self.current["result"] = result
            self.current["ended_at"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
            self._save()
            return True

    def edit(self, rid, **fields):
        """設定画面からの修正 (勝敗の付け直しなど)"""
        with self.lock:
            rec = next((r for r in self.records if r["id"] == rid), None)
            if rec is None:
                return False
            if "result" in fields:
                rec["result"] = fields["result"] if fields["result"] in ("win", "lose") else None
                if rec is self.current:
                    rec["result_fixed"] = True  # 手で付けた勝敗は、結果画面の自動判定で上書きしない
            if "seen" in fields:  # 選出 (対戦に出てきたポケモン) の修正: {"me": [...], "opp": [...]}
                for side, keys in (fields["seen"] or {}).items():
                    if side not in ("me", "opp") or not isinstance(keys, list):
                        continue
                    party = rec.get(side) or []
                    keys = [k for k in dict.fromkeys(str(k) for k in keys) if k in party][: self.MAX_PICK]
                    rec["seen"][side] = keys  # メガシンカの記録は選出とは別 (選出から外しても変えない)
            if "form" in fields:  # 姿 (フォルム) の修正 (メガシンカの修正より先に): {"side", "from": 今のキー, "to": 新しいキー}
                f = fields["form"] or {}
                side, old, new = f.get("side"), str(f.get("from") or ""), str(f.get("to") or "")
                party = rec.get(side) if side in ("me", "opp") else None
                if party and old in party and new and new not in party and \
                        (resolve(old) or {}).get("species") == (resolve(new) or {}).get("species"):
                    rec[side] = [new if k == old else k for k in party]
                    rec["seen"][side] = [new if k == old else k for k in rec["seen"][side]]
                    if (rec.get("mega") or {}).get(side) == old:  # メガシンカしていれば、その姿のメガシンカに
                        rec["mega"][side] = new
                        rec.setdefault("mega_form", {})[side] = (mega_forms_of(new) or [None])[0]
            if "add" in fields:  # パーティに足りないポケモンを追加: {"side", "to": キー}
                f = fields["add"] or {}
                side, new = f.get("side"), str(f.get("to") or "")
                if side not in ("me", "opp") or not new:
                    return False
                party = rec.setdefault(side, [])
                if len(party) >= self.PARTY_SIZE or any(_species(k) == _species(new) for k in party):
                    return False  # 6 匹まで・同じポケモンは 1 匹まで
                party.append(new)
            if "replace" in fields:  # 誤検出したポケモンを別のポケモンに: {"side", "from": 今のキー, "to": 新しいキー}
                f = fields["replace"] or {}
                side, old, new = f.get("side"), str(f.get("from") or ""), str(f.get("to") or "")
                party = rec.get(side) if side in ("me", "opp") else None
                if not (party and old in party and new) or \
                        any(_species(k) == _species(new) for k in party if k != old):
                    return False  # 同じポケモンはパーティに 1 匹まで
                rec[side] = [new if k == old else k for k in party]
                rec["seen"][side] = [new if k == old else k for k in rec["seen"][side]]
                if (rec.get("mega") or {}).get(side) == old:  # メガシンカの記録は、新しいポケモンがメガシンカできなければ外す
                    megas = mega_forms_of(new)
                    rec["mega"][side] = new if megas else None
                    rec.setdefault("mega_form", {})[side] = megas[0] if megas else None
            if "mega" in fields:  # メガシンカの修正: {"side": "me"/"opp", "form": メガシンカ後の姿 or null}
                m = fields["mega"] or {}
                side, form = m.get("side"), m.get("form")
                if side in ("me", "opp"):
                    rec.setdefault("mega", {"me": None, "opp": None})
                    rec.setdefault("mega_form", {"me": None, "opp": None})
                    if not form:
                        rec["mega"][side] = rec["mega_form"][side] = None
                    else:
                        base = next((k for k in rec.get(side) or [] if str(form) in mega_forms_of(k)), None)
                        if base:  # パーティにいるポケモンのメガシンカだけ (1 人 1 匹なので入れ替え。選出は変えない)
                            rec["mega"][side], rec["mega_form"][side] = base, str(form)
            if "note" in fields:  # 対戦ごとの短いメモ
                note = " ".join(str(fields["note"] or "").split())[:200]
                if note:
                    rec["note"] = note
                else:
                    rec.pop("note", None)
            self._save()
            return True

    def delete(self, rid):
        with self.lock:
            rec = next((r for r in self.records if r["id"] == rid), None)
            if rec is None:
                return False
            self.records.remove(rec)
            if self.current is rec:
                self.current = None
            self._save()
            return True

    def flush(self):
        with self.lock:
            if self._dirty_at:
                self._save()

    def _save(self):
        """保存する。Windows で他のソフト (エディタ・ウイルス対策・OneDrive 等) がファイルを開いていて
        置き換えられないときは、少し待って取り直し、それでもだめなら直接書き込む。"""
        self._dirty_at = 0.0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(self.records, ensure_ascii=False, indent=1)
        tmp = self.path.with_suffix(".tmp")
        for i in range(5):
            try:
                tmp.write_text(text, encoding="utf-8")
                tmp.replace(self.path)
                return
            except PermissionError:
                time.sleep(0.1 * (i + 1))
        self.path.write_text(text, encoding="utf-8")  # 失敗すれば例外 (画面に「保存できませんでした」と出る)

    # ---- 集計 ----

    def list(self, days=None, start=None, end=None):
        """days: 直近何日か / start, end: 期間 ('YYYY-MM-DD'。シーズンで絞り込むとき。どちらも含む)"""
        with self.lock:
            recs = [dict(r) for r in self.records]
        if days:
            since = datetime.datetime.now().astimezone() - datetime.timedelta(days=days)
            recs = [r for r in recs if datetime.datetime.fromisoformat(r["started_at"]) >= since]
        if start:
            recs = [r for r in recs if r["started_at"][:10] >= start]
        if end:
            recs = [r for r in recs if r["started_at"][:10] <= end]
        return recs


def party_groups(records, usage):
    """自分のパーティごとに対戦を分ける。パーティは 6 匹の組み合わせ (並び順は問わない)。
    姿 (シャリタツのそった・のびたすがた等) が違えば別のパーティ。
    6 匹そろっていない記録 (読み取れなかった等) や、姿の分からない「シャリタツ」を含む記録は、
    それに当てはまる 6 匹のパーティのうち、いちばん多く使ったものに入れる。
    戻り値: (パーティの一覧 [{"id", "members": 最新の対戦の並び, "battles", "wins"}], {記録の id: パーティの id})"""
    def sig(r):
        return frozenset(r.get("me") or [])

    def sure(s_):  # 6 匹そろっていて、姿の分からないキーが無い
        return len(s_) >= 6 and not any(_vague(k) for k in s_)

    def fits(s_, f):  # 一部だけ・姿の分からない記録 s_ が、パーティ f に当てはまるか
        sps = {_species(k, usage) for k in f}
        return all(k in f or (_vague(k) and _species(k, usage) in sps) for k in s_)

    full = defaultdict(list)
    for r in records:
        if sure(sig(r)):
            full[sig(r)].append(r)
    assign = {}
    groups = defaultdict(list)
    for r in records:
        s_ = sig(r)
        if not s_:
            continue
        if s_ not in full:
            sup = [f for f in full if fits(s_, f)]
            if sup:
                s_ = max(sup, key=lambda f: len(full[f]))
        key = "-".join(sorted(s_))
        assign[r["id"]] = key
        groups[key].append(r)
    out = []
    for key, rs in groups.items():
        latest = max(rs, key=lambda r: r["started_at"])
        done = [r for r in rs if r.get("result") in ("win", "lose")]
        out.append({"id": key, "members": list(latest.get("me") or []), "battles": len(done),
                    "wins": sum(1 for r in done if r["result"] == "win"), "records": len(rs),
                    "last": latest["started_at"]})
    out.sort(key=lambda x: x["last"], reverse=True)   # よく使ったパーティから (同じ回数なら最近使った方から)
    out.sort(key=lambda x: -x["records"])
    return out, assign


def summarize(records, usage):
    """集計: 全体・日ごと・相手のポケモン別・自分のポケモン別・自分の選出の組み合わせ・メガシンカ"""
    done = [r for r in records if r.get("result") in ("win", "lose")]
    win = lambda rs: sum(1 for r in rs if r["result"] == "win")

    def rate(w, n):
        return round(w / n * 100, 1) if n else None

    out = {"total": {"battles": len(done), "wins": win(done), "losses": len(done) - win(done),
                     "rate": rate(win(done), len(done)), "unknown": len(records) - len(done)}}
    # 日ごと
    days = defaultdict(list)
    for r in done:
        days[r["started_at"][:10]].append(r)
    out["daily"] = [{"date": d, "battles": len(rs), "wins": win(rs), "rate": rate(win(rs), len(rs))}
                    for d, rs in sorted(days.items(), reverse=True)]

    def pokemon_table(side, top=None):
        in_party, picked = defaultdict(list), defaultdict(list)
        for r in done:
            for k in set(r.get(side) or []):
                in_party[k].append(r)
            for k in set(r["seen"].get(side) or []):
                picked[k].append(r)
        rows = []
        for k in set(in_party) | set(picked):
            info = resolve(k, usage) or {}
            p, s = in_party.get(k, []), picked.get(k, [])
            rows.append({"key": k, "display": info.get("display") or k, "sprite": info.get("sprite"),
                         "in_party": len(p), "party_rate": rate(len(p), len(done)),
                         "picked": len(s), "pick_rate": rate(len(s), len(p)) if p else None,
                         "win_rate_in_party": rate(win(p), len(p)), "win_rate_picked": rate(win(s), len(s))})
        rows.sort(key=lambda x: (-x["in_party"], -x["picked"]))
        return rows[:top] if top else rows

    out["opp_pokemon"] = pokemon_table("opp")
    out["my_pokemon"] = pokemon_table("me")
    # 自分の選出 (対戦に出したポケモンの組み合わせ)
    # 先発 (最初に出てきた 2 匹) と後発 (その後に出てきたポケモン) ごと。同じ 4 匹でも先発が違えば別に数える
    combos = defaultdict(list)
    for r in done:
        seen = list(dict.fromkeys(r["seen"].get("me") or []))
        if len(seen) >= 2:
            combos[(tuple(sorted(seen[:2])), tuple(sorted(seen[2:])))].append(r)
    def party_order(ks, rs):
        """組み合わせの並び: 対戦一覧と同じく、パーティ (選出画面) の順 (いちばん新しい対戦のパーティで)"""
        party = rs[-1].get("me") or []
        species = [(resolve(k, usage) or {}).get("species") for k in party]

        def pos(k):
            if k in party:
                return party.index(k)
            sp = (resolve(k, usage) or {}).get("species")  # 姿 (フォルム) だけ違うときは種族で
            return species.index(sp) if sp in species else len(party)
        return sorted(ks, key=pos)

    def brief(k):
        info = resolve(k, usage) or {}
        return {"key": k, "display": info.get("display") or k, "sprite": info.get("sprite")}

    out["my_combos"] = sorted(
        ({"lead": [brief(k) for k in party_order(lead, rs)], "back": [brief(k) for k in party_order(back, rs)],
          "battles": len(rs), "wins": win(rs), "rate": rate(win(rs), len(rs))} for (lead, back), rs in combos.items()),
        key=lambda x: -x["battles"])[:15]
    # メガシンカ (メガシンカ後の姿で表示)
    mega = {}
    for side in ("me", "opp"):
        c = defaultdict(list)  # メガシンカ後の姿ごと (メガリザードン X と Y は別に数える)
        for r in done:
            if (r.get("mega") or {}).get(side):
                c[mega_form_of(r, side, usage) or r["mega"][side]].append(r)
        rows = []
        for k, rs in c.items():
            info = resolve(k, usage) or {}
            rows.append({"key": k, "display": info.get("display") or k, "sprite": info.get("sprite"),
                         "battles": len(rs), "rate": rate(win(rs), len(rs))})
        mega[side] = sorted(rows, key=lambda x: -x["battles"])
    out["mega"] = mega
    return out


def mega_form_of(rec, side, usage):
    """記録の、メガシンカ後の姿のキー (例: Charizard-Mega-Y)。
    メガシンカ後の姿を記録していない (以前の版の) 記録は、メガシンカ前のポケモンから決める
    (メガシンカ先が 1 つならそれ、複数ならメガストーンの採用率がいちばん高いもの)"""
    form = (rec.get("mega_form") or {}).get(side)
    if form:
        return form
    base = (rec.get("mega") or {}).get(side)
    if not base:
        return None
    info = resolve(base, usage) or {}
    forms = mega_forms(info.get("species") or "")
    if len(forms) == 1:
        return forms[0]
    entry = usage.get(info.get("key")) if info.get("key") else None
    rates = {m.get("key"): m.get("pct", 0) for m in (entry or {}).get("mega") or []}
    return max(forms, key=lambda f: rates.get(f, -1)) if forms else None
