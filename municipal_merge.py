# -*- coding: utf-8 -*-
"""県ごとに分割した巡回結果（data/shards/*.json）を data/municipal.json にまとめる。

municipal.py を1本で282自治体まわすと GitHub Actions の上限6時間に収まらないため、
CI では県ごとに8本に分けて走らせている。そのシャードを合流させるのがこれ。

方針は municipal.py の単体実行と同じで、
  ・1件でも取れた自治体は、その結果で丸ごと置き換える
  ・0件だった自治体は、前回の結果をそのまま残す
巡回が一時的にこけた週に、既存データを消してしまわないようにするため。
県が丸ごと落ちた週は、その県だけ前回のデータで据え置きになる。

使い方:
    python3 municipal_merge.py data/shards          # ディレクトリ
    python3 municipal_merge.py a.json b.json        # ファイルを直接
"""
import json, os, sys

import muni_filter

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "data", "municipal.json")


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
    for p in paths:
        recs = load(p)
        if recs is None:
            continue
        per = {}
        for r in recs:
            per.setdefault(r["muni"], []).append(r)
        for muni, rs in per.items():
            if rs:                      # 0件なら前回を残す
                by_muni[muni] = rs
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
    print("\n住民・個人向けとして除外: {}件".format(len(dropped)))
    print("合計 {}件 / {}自治体 → data/municipal.json".format(len(out), len(by_muni)))
    print("  今回の巡回で更新: {}自治体".format(len(touched)))
    if stale:
        print("  前回のまま据え置き: {}自治体 … {}".format(
            len(stale), "、".join(stale[:12]) + ("ほか" if len(stale) > 12 else "")))


if __name__ == "__main__":
    main()
