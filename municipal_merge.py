# -*- coding: utf-8 -*-
"""県ごとに分割した巡回結果（data/shards/*.json）を data/municipal.json にまとめる。

municipal.py を1本で282自治体まわすと GitHub Actions の上限6時間に収まらないため、
CI では県ごとに8本に分けて走らせている。そのシャードを合流させるのがこれ。

方針:
  ・0件だった自治体は、前回の結果をそのまま残す
  ・1件でも取れた自治体は、今回のぶんで置き換える。ただし前回あって今回
    見つからなかったものは、捨てる前にURLを直接叩いて生死を確かめる

最後のひとつが肝で、2026-12-12に入れた。巡回は1自治体240ページで打ち切るため、
大きいサイトでは実在する制度ページまで届かないことがある。「見つからなかった」と
「無くなった」は別物なのに、発見できたかどうかだけで判断すると、生きている制度が
毎週じわじわ落ちていく。

実際、12/11は消36件・増54件で、消えた側に「長崎県 中小・小規模事業者賃上げ対策
緊急支援事業」「施設園芸等燃油価格高騰対策事業費補助金」といった本物が混ざっていた。
いったん「直近2回のどちらかで見つかれば残す」方式にしたが、12/12の巡回で据え置いた
27件のうち24件が2回続けて見つからず落ちた。落ちた25件のURLを叩いたら23件が
HTTP 200 で現存していた（本当の404は別府市の1件だけ）。回数を増やすのは
先送りにしかならないので、発見に頼るのをやめて直接確かめることにした。

使い方:
    python3 municipal_merge.py data/shards          # ディレクトリ
    python3 municipal_merge.py a.json b.json        # ファイルを直接
"""
import concurrent.futures
import json, os, sys, time
import urllib.error

import muni_filter
import municipal

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "data", "municipal.json")

# 生死の確認そのものに失敗した（接続できない・5xx が返る）レコードを、
# 何回ぶん残すか。サイト側の一時的な不調で消さないための保険であって、
# 「見つからなかった」ぶんの猶予ではない。そちらは下の recheck が判断する。
MAX_MISS = 1

# 確認の並列数。相手は自治体サイトなので、1件ごとに municipal.DELAY だけ待つ。
RECHECK_WORKERS = int(os.environ.get("MUNI_RECHECK_WORKERS", "4"))


def load(path):
    try:
        with open(path, encoding="utf-8") as f:
            recs = json.load(f)
    except (OSError, ValueError) as e:
        print("  ! {} を読めません: {} {}".format(path, type(e).__name__, e))
        return None
    if not isinstance(recs, list):
        print("  ! {} が配列ではありません".format(path))
        return None
    return recs


def split_muni(prev, fresh):
    """同じ自治体の今回ぶんと、前回あって今回見つからなかったぶんに分ける。

    自治体の中では URL が一意なので、URL を同一性の手がかりにする。
    ここで扱うのは「今回この自治体を巡回できた」場合だけ。0件だった自治体は
    呼び出し側が前回のまま据え置く（巡回がこけただけの自治体を消さないため）。
    """
    seen, uniq = set(), []
    for r in fresh:
        if r["url"] in seen:        # 同じページを2回拾った場合は先勝ち
            continue
        seen.add(r["url"])
        r.pop("miss", None)
        uniq.append(r)
    out = fold_by_title(uniq)
    missing = [r for r in prev if r["url"] not in seen]
    return out, missing


def fold_by_title(records):
    """同じ自治体の中で、題名が一致するものを1件に畳む。出てきた順は保つ。

    畳んだ結果は「そのまとまりで最初に出てきた位置」に置く。build.py が
    municipal.json の並び順をそのままサイトに出すので、ここで順番を
    変えると中身が同じでもページの表示順が入れ替わってしまう。
    """
    groups, index = [], {}
    for r in records:
        k = _title_key(r.get("title"))
        if k in index:
            groups[index[k]].append(r)
        else:
            index[k] = len(groups)
            groups.append([r])
    return [_fold(g) for g in groups]


def _title_key(title):
    """題名から空白を全部抜いたもの。全角スペースも str.split() が落とす。"""
    return "".join((title or "").split())


# 畳むときに、残すほうが空なら落とすほうからもらう値
_FOLD_FIELDS = ("deadline", "max", "rate", "dept", "excerpt")


def _fold(group):
    """自治体のサイトが同じ記事を複数のパスで出していることへの対処。

    八代市の /kiji00327174/ と /bousai/kiji00327174/、人吉市の /toppage/boshu/2450520 と
    /jigyosha/nogyo_ringyo/2450520 のように、同じ記事IDに2つの入口があるCMSが多い。
    URLが違うので別の制度として数えられ、掲載件数が水増しされる。2026-12-23時点で
    14組28件あった。同じ自治体で題名まで一致するものが別の制度であることは、まず無い。

    残すURLは、巡回でどちらを先に見つけたかに左右されないよう、短いもの→辞書順で決める。
    run ごとに勝つURLが入れ替わると、ありもしない「増えた・消えた」が毎回出てしまう。
    締切・上限・補助率は、片方のページにしか書かれていないことがあるのでもらっておく。
    """
    if len(group) == 1:
        return group[0]
    keep = min(group, key=lambda r: (len(r["url"]), r["url"]))
    for r in group:
        if r is keep:
            continue
        for f in _FOLD_FIELDS:
            if not keep.get(f) and r.get(f):
                keep[f] = r[f]
    return keep


def _probe(rec):
    """1件のURLを叩いて ("alive"|"gone"|"unknown", レコード) を返す。

    alive なら中身を取り直す。制度名も締切も変わっていることがあるので、
    前回の内容を使い回さず、いま出ているページから作り直す。
    gone は 404/410 か、ページは生きていても もう制度ページとして通らない場合
    （一覧ページに作り替えられた、住民向けに変わった等）。
    unknown は接続できなかった場合で、判断を保留する。
    """
    url, name = rec["url"], rec.get("muni", "")
    try:
        try:
            _, h = municipal.fetch(url, 20)
        except urllib.error.HTTPError as e:
            return ("gone" if e.code in (404, 410) else "unknown"), rec
        except Exception:
            return "unknown", rec
    finally:
        time.sleep(municipal.DELAY)

    # 巡回側（municipal.py の harvest）と同じ判定を通す。片方だけ緩いと、
    # 巡回では弾くものが確認では残る、という食い違いが起きる。
    title = municipal.page_title(h)
    h1 = municipal.page_h1(h)
    if h1 and (title in ("", name) or len(title) <= max(4, len(name))
               or (not municipal.HIT_RE.search(title) and municipal.HIT_RE.search(h1))):
        title = h1
    if not (title and municipal.HIT_RE.search(title)
            and not municipal.NG_RE.search(title)):
        return "gone", rec

    new = municipal.extract(url, h)
    new["title"] = municipal.clean_title(new["title"], name)
    if (municipal.is_hub(new["title"]) or not municipal.HIT_RE.search(new["title"])
            or municipal.NG_RE.search(new["title"])
            or not (muni_filter.is_business(new["title"])
                    or new.get("biz_body"))):
        return "gone", rec
    new.update({"pref": rec["pref"], "muni": name})
    return "alive", new


def recheck(missing):
    """見つからなかったぶんをまとめて確認する。入力の順序は保たれる。"""
    alive, gone, unknown = [], [], []
    if not missing:
        return alive, gone, unknown
    workers = max(1, min(RECHECK_WORKERS, len(missing)))
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as ex:
        for state, rec in ex.map(_probe, missing):
            {"alive": alive, "gone": gone}.get(state, unknown).append(rec)
    return alive, gone, unknown


def shard_paths(args):
    paths = []
    for a in args:
        p = a if os.path.isabs(a) else os.path.join(ROOT, a)
        if os.path.isdir(p):
            paths += [os.path.join(p, n) for n in sorted(os.listdir(p))
                      if n.endswith(".json")]
        else:
            paths.append(p)
    return paths


def main():
    args = sys.argv[1:] or ["data/shards"]
    paths = shard_paths(args)
    if not paths:
        sys.exit("シャードが1つも見つかりません: {}".format(" ".join(args)))

    by_muni = {}
    before = load(OUT) if os.path.exists(OUT) else []
    for r in (before or []):
        by_muni.setdefault(r["muni"], []).append(r)
    kept = dict(by_muni)

    touched = set()
    missing_all = []
    for p in paths:
        recs = load(p)
        if recs is None:
            continue
        per = {}
        for r in recs:
            per.setdefault(r["muni"], []).append(r)
        for muni, rs in per.items():
            if rs:                      # 0件なら前回を残す
                by_muni[muni], missing = split_muni(by_muni.get(muni, []), rs)
                missing_all += missing
                touched.add(muni)
        print("  {} … {}件 / {}自治体".format(
            os.path.basename(p), len(recs), len(per)))

    # 前回あって今回見つからなかったぶんを、捨てる前に直接叩いて確かめる。
    if missing_all:
        print("\n今回見つからなかった {}件を直接確認します…".format(len(missing_all)),
              flush=True)
    alive, gone, unknown = recheck(missing_all)
    carried = 0
    for r in alive:                     # 生きていた。中身は取り直してある
        r.pop("miss", None)
        by_muni[r["muni"]].append(r)
    for r in unknown:                   # 確認できなかった。保険の回数ぶんだけ残す
        m = int(r.get("miss", 0)) + 1
        if m <= MAX_MISS:
            by_muni[r["muni"]].append(dict(r, miss=m))
            carried += 1

    # 前回ぶんを戻したあとに、もう一度だけ題名で畳む。split_muni の畳み込みは
    # 「今回拾った分」の中だけで効くので、同じ記事に入口が2つある自治体では、
    # 今回Aで見つかり前回Bだったときに B が recheck で生き返って二重に残る。
    # 巡回のたびにどちらを先に見つけるかが変わるので、2026-12-23に0組へ掃除した
    # ものが翌日の巡回で8組もどっていた。ここに置くと、今回巡回できなかった
    # 自治体（前回のまま据え置き）のぶんも次の合流で掃除される。
    # 変数名に注意: kept は上で取った「前回の自治体名」の控えで、下の据え置き
    # 判定に使う。ここで使い回すと set() にかけたとき dict が入って落ちる。
    folded = 0
    for muni, rs in by_muni.items():
        if len(rs) > 1:
            uniq = fold_by_title(rs)
            folded += len(rs) - len(uniq)
            by_muni[muni] = uniq

    # 並べ替えない。前回のファイルの自治体順をそのまま保ち、新しい自治体だけ
    # 後ろに足す（municipal.py の単体実行と同じ）。build.py は municipal.json の
    # 並び順をそのまま県ページ・市区町村ページ・sitemap に反映するので、
    # ここで並べ替えると中身が同じでもサイトの表示順が入れ替わってしまう。
    out = [r for v in by_muni.values() for r in v]

    # 住民・個人向けの制度を落とす。合流のあとに当てるのは、前回のまま据え置いた
    # 自治体（今回0件だった県）のデータにも効かせるため。ここで当てておけば、
    # ルールを足したときに1時間半かけて巡回し直さなくても、次の合流で掃除される。
    out, dropped = muni_filter.split(out)
    tmp = OUT + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    os.replace(tmp, OUT)

    stale = sorted(set(kept) - touched)
    if missing_all:
        print("  うち生きていた: {}件（復活）／無くなっていた: {}件／"
              "確認できず据え置き: {}件".format(len(alive), len(gone), carried))
    print("\n同じ記事の二重計上として畳んだ: {}件".format(folded))
    print("住民・個人向けとして除外: {}件".format(len(dropped)))
    print("合計 {}件 / {}自治体 → data/municipal.json".format(len(out), len(by_muni)))
    print("  今回の巡回で更新: {}自治体".format(len(touched)))
    if stale:
        print("  前回のまま据え置き: {}自治体 … {}".format(
            len(stale), "、".join(stale[:12]) + ("ほか" if len(stale) > 12 else "")))


if __name__ == "__main__":
    main()
