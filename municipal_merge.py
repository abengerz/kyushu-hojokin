# -*- coding: utf-8 -*-
"""県ごとに分割した巡回結果（data/shards/*.json）を data/municipal.json にまとめる。

municipal.py を1本で282自治体まわすと GitHub Actions の上限6時間に収まらないため、
CI では県ごとに8本に分けて走らせている。そのシャードを合流させるのがこれ。

方針:
  ・0件だった自治体は、前回の結果をそのまま残す
  ・1件でも取れた自治体は、今回のぶんと前回のぶんを突き合わせ、
    「直近2回のどちらかで見つかったもの」を残す

後者は2026-12-12に変更した。それまでは今回のぶんで丸ごと置き換えていたが、
巡回は1自治体240ページで打ち切るので毎回わずかに違う範囲しか見ておらず、
実在する制度が出たり消えたりしていた。12/11の巡回では消36件・増54件で、
消えた側に「長崎県 中小・小規模事業者賃上げ対策緊急支援事業」
「畜産用飼料価格高騰対策費補助金」といった本物が混ざっていた。
1回見つからなかっただけでは落とさず、2回続けて見つからなければ落とす。

使い方:
    python3 municipal_merge.py data/shards          # ディレクトリ
    python3 municipal_merge.py a.json b.json        # ファイルを直接
"""
import json, os, sys

import muni_filter

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "data", "municipal.json")

# 何回続けて見つからなかったら落とすか。1なら「直近2回のどちらかで
# 見つかったものを残す」。増やすほど、終了した制度が残り続ける。
MAX_MISS = 1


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


def merge_muni(prev, fresh):
    """同じ自治体の前回ぶんと今回ぶんを突き合わせる。

    今回見つかったものは miss を消す（0扱い）。今回見つからなかったものは
    miss を1つ増やし、MAX_MISS を超えたら落とす。自治体の中では URL が
    一意なので、URL を同一性の手がかりにする。

    ここで扱うのは「今回この自治体を巡回できた」場合だけ。0件だった自治体は
    呼び出し側が前回のまま据え置くので、miss は増えない（巡回がこけただけの
    自治体のデータが、回数を重ねて消えてしまわないようにするため）。
    """
    out, seen = [], set()
    for r in fresh:
        if r["url"] in seen:        # 同じページを2回拾った場合は先勝ち
            continue
        seen.add(r["url"])
        r.pop("miss", None)
        out.append(r)
    carried = 0
    for r in prev:
        if r["url"] in seen:
            continue
        m = int(r.get("miss", 0)) + 1
        if m <= MAX_MISS:
            out.append(dict(r, miss=m))
            carried += 1
    return out, carried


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
    carried_total = 0
    for p in paths:
        recs = load(p)
        if recs is None:
            continue
        per = {}
        for r in recs:
            per.setdefault(r["muni"], []).append(r)
        for muni, rs in per.items():
            if rs:                      # 0件なら前回を残す
                by_muni[muni], c = merge_muni(by_muni.get(muni, []), rs)
                carried_total += c
                touched.add(muni)
        print("  {} … {}件 / {}自治体".format(
            os.path.basename(p), len(recs), len(per)))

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
    print("\n今回は見つからなかったが据え置き: {}件（次も見つからなければ落とす）"
          .format(carried_total))
    print("住民・個人向けとして除外: {}件".format(len(dropped)))
    print("合計 {}件 / {}自治体 → data/municipal.json".format(len(out), len(by_muni)))
    print("  今回の巡回で更新: {}自治体".format(len(touched)))
    if stale:
        print("  前回のまま据え置き: {}自治体 … {}".format(
            len(stale), "、".join(stale[:12]) + ("ほか" if len(stale) > 12 else "")))


if __name__ == "__main__":
    main()
