import json, time, urllib.parse, urllib.request, os, sys

BASE = "https://api.jgrants-portal.go.jp/exp/v1/public/subsidies"
PREFS = ["福岡県","佐賀県","長崎県","熊本県","大分県","宮崎県","鹿児島県","沖縄県"]
KEYWORDS = ["補助","助成","支援","事業","導入","設備","人材","創業","販路","観光",
            "農業","漁業","林業","育成","雇用","デジタル","環境","省エネ","研究","開発",
            "商品","施設","整備","促進","地域","中小企業","賃上げ","輸出","海外","改善",
            "安全","医療","福祉","子育て","women","女性","起業","店舗","IT","AI",
            "生産性","脱炭素","再生","連携","展示","認証","感染","防災","教育","訓練"]

def get(url, tries=3):
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"Accept":"application/json","User-Agent":"kyushu-hojokin/1.0"})
            with urllib.request.urlopen(req, timeout=40) as r:
                return json.loads(r.read().decode("utf-8"))
        except Exception as e:
            if i == tries-1:
                print("ERR", url[:120], e, file=sys.stderr); return None
            time.sleep(1.5*(i+1))

index = {}
for pref in PREFS:
    for kw in KEYWORDS:
        q = urllib.parse.urlencode({"keyword":kw,"sort":"created_date","order":"DESC",
                                    "acceptance":"0","target_area_search":pref})
        d = get(f"{BASE}?{q}")
        if not d: continue
        for r in (d.get("result") or []):
            index.setdefault(r["id"], r)
        time.sleep(0.15)
    print(f"{pref} done, cumulative={len(index)}", flush=True)

print("total unique:", len(index), flush=True)
DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)),"data")
os.makedirs(DATA, exist_ok=True)
out = os.path.join(DATA,"index.json")

# 取れなかったときに、前回ぶんを空で上書きしない。
#
# 2026-12-29、jGrants の API が TLS ごと落ちた（ポータル本体も503）。
# 全リクエストが SSL エラーで、index は0件。それをそのまま書き出して
# コミットしたため、build.py が「index.json が空です」で止まり、
# 巡回の結果ごとサイトが公開できなくなった（deploy が2回連続で失敗）。
#
# 向こうが落ちているのはこちらでは直せないが、巻き添えで古いデータまで
# 消す必要はない。0件、または前回の半分未満しか取れなかったときは、
# 書かずに終わる。前回ぶんがそのまま残り、サイトは公開され続ける。
prev = 0
if os.path.exists(out):
    try:
        prev = len(json.load(open(out, encoding="utf-8")))
    except Exception:
        prev = 0
if prev and len(index) < max(1, prev // 2):
    print(f"WARN jGrantsから{len(index)}件しか取れなかった（前回{prev}件）。"
          f"書き込みを見送り、前回ぶんを残す。", file=sys.stderr, flush=True)
    sys.exit(0)

json.dump(index, open(out,"w",encoding="utf-8"), ensure_ascii=False, separators=(",",":"))

KEEP = ("id","name","title","subsidy_catch_phrase","detail","use_purpose","industry",
        "target_area_search","target_area_detail","target_number_of_employees",
        "subsidy_rate","subsidy_max_limit","acceptance_start_datetime","acceptance_end_datetime",
        "project_end_deadline","request_reception_presence","is_enable_multiple_request",
        "front_subsidy_detail_page_url","institution_name")

details = {}
ids = list(index.keys())
for i, sid in enumerate(ids):
    d = get(f"{BASE}/id/{sid}")
    if d and d.get("result"):
        r0 = d["result"][0]
        # 添付ファイル（base64）等の巨大フィールドは捨てて、サイト生成に使う項目だけ残す
        details[sid] = {k: r0.get(k) for k in KEEP}
    if i % 50 == 0: print(f"detail {i}/{len(ids)}", flush=True)
    time.sleep(0.12)
json.dump(details, open(os.path.join(os.path.dirname(os.path.abspath(__file__)),"data","details.json"),"w",encoding="utf-8"), ensure_ascii=False, separators=(",",":"))
print("details:", len(details), flush=True)
