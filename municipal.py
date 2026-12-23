# -*- coding: utf-8 -*-
"""九州・沖縄の自治体サイトから、事業者向けの補助金・助成金ページを収集する。

jGrants には市区町村の独自制度がほとんど登録されていないため、一次情報である
自治体サイトを直接巡回する。やっていることは検索エンジンと同じで、

  ・ページのタイトル
  ・金額／補助率／締切などの事実データ
  ・公式ページへのリンク

だけを取得する。本文の複製はしない。robots.txt を尊重し、1ホストあたり
1秒に1リクエスト以下に抑える。取得済みURLはキャッシュするので再実行は軽い。

使い方:
    python3 municipal.py                 # 全自治体（data/municipal.json を更新）
    python3 municipal.py 久留米市 都城市     # 指定した自治体だけ
    python3 municipal.py --pref 宮崎県     # 県を指定（県庁サイトも含む）
    python3 municipal.py --pref 宮崎県 --out data/shards/miyazaki.json
                                         # 分割実行。担当分だけを別ファイルに出す。
                                         # まとめるのは municipal_merge.py
"""
import datetime, gzip, html, json, os, re, socket, sys, threading, time
import muni_filter
import ssl
import urllib.error, urllib.parse, urllib.request

CACHE_LOCK = threading.Lock()
CACHE_V = "2"      # muni_cache.json の形式。変えたらキャッシュは作り直される


def save_json(path, obj, indent=None):
    """書き込み途中で落ちてもファイルを壊さないよう、一時ファイル経由で置き換える。"""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        if indent:
            json.dump(obj, f, ensure_ascii=False, indent=indent)
        else:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)

def join_url(base, href):
    """壊れた href で巡回ごと止まらないようにする。

    全角「＃」などを含む href は urljoin のあと urlparse が
    ValueError（netloc contains invalid characters under NFKC
    normalization）を投げる。1件のリンクのせいでその自治体の巡回が
    丸ごと落ちるので、ここで握りつぶして None を返す。
    実際、唐津市が href="＃sidebar" で全ページ取得できていなかった。
    """
    try:
        u = urllib.parse.urljoin(base, href).split("#")[0]
        urllib.parse.urlparse(u)          # ここで弾かれるものを先に検出する
        return u
    except ValueError:
        return None


ROOT = os.path.dirname(os.path.abspath(__file__))
UA = ("Mozilla/5.0 (compatible; kyushu-hojokin-bot/1.0; "
      "+https://hojokin.avengerz-japan.com/)")
DELAY = float(os.environ.get("MUNI_DELAY", "0.8"))     # 1ホストあたりの待ち時間（秒）
MAX_PAGES = int(os.environ.get("MUNI_MAX_PAGES", "320"))  # 1自治体あたりの上限
MAX_DEPTH = int(os.environ.get("MUNI_MAX_DEPTH", "2"))

# ---- 対象自治体（トップページだけ指定すれば、事業者向けセクションは自動発見する）----
PREF_SITES = [
 ("福岡県", "福岡県", "https://www.pref.fukuoka.lg.jp/"),
 ("佐賀県", "佐賀県", "https://www.pref.saga.lg.jp/"),
 ("長崎県", "長崎県", "https://www.pref.nagasaki.jp/"),
 ("熊本県", "熊本県", "https://www.pref.kumamoto.jp/"),
 ("大分県", "大分県", "https://www.pref.oita.jp/"),
 ("宮崎県", "宮崎県", "https://www.pref.miyazaki.lg.jp/"),
 ("鹿児島県", "鹿児島県", "https://www.pref.kagoshima.jp/"),
 # pref.okinawa.jp でも開くが、中のリンクはすべて pref.okinawa.lg.jp を指す。
 # ホスト不一致で全リンクが捨てられ 36件→10件に落ちていた（2026-12-07 修正）。
 ("沖縄県", "沖縄県", "https://www.pref.okinawa.lg.jp/"),
]


# Wikidata の登録URLが英語版サイト等で使えないもの、ドメイン移転したもの
SITE_OVERRIDE = {
    "平戸市": "https://www.city.hirado.nagasaki.jp/",
    # 2026-12-07 点検で修正
    # 旧 takamori.kumamoto.jp はゾーンごと NXDOMAIN。町がドメインを移した。
    # （takamori.town は「テスト高森」という96バイトの別物なので使わない）
    "高森町": "https://www.town.kumamoto-takamori.lg.jp/",
    # 2026-12-08 点検で修正
    # www.kimotsuki-town.jp は本文20バイトの壊れたページを返す（UAを変えても同じ）。
    # www 無しが本物（57KB・リンク133本）。
    "肝付町": "https://kimotsuki-town.jp/",
    # 2026-12-16 点検で修正
    # city.imari.saga.jp は「新しいアドレスへ移動しました」の案内1枚（本文2,316字・
    # リンク1本）。HTTPリダイレクトではなく meta refresh なので urllib は追わず、
    # 唯一の lg.jp へのリンクもホスト不一致で捨てられて1ページで終わっていた。
    "伊万里市": "https://www.city.imari.lg.jp/",
    # トップは「くらし・行政／移住／観光」の3リンクだけの振り分け玄関。
    # ENTRY_RE に当たる語が無いので入口0件→サイト全体モードになり、さらに玄関が
    # 深さを1段食うため制度ページが MAX_DEPTH の外に出ていた。本体は /default.html。
    "苓北町": "https://reihoku-kumamoto.jp/default.html",
}


def load_sites():
    """data/municipalities.json（Wikidata由来・九州沖縄276市町村）＋8県。"""
    fp = os.path.join(ROOT, "data", "municipalities.json")
    sites = list(PREF_SITES)
    if os.path.exists(fp):
        for m in json.load(open(fp, encoding="utf-8")):
            url = SITE_OVERRIDE.get(m["muni"], m.get("site"))
            if url:
                sites.append((m["pref"], m["muni"], url))
    return sites


SITES = load_sites()

ENTRY_RE = re.compile(r"事業者|産業|ビジネス|商工|企業|しごと|仕事|農林|水産|観光|創業|起業|雇用|就労")
HIT_RE = re.compile(r"補助金|助成金|支援金|奨励金|給付金|利子補給|補助事業|支援事業|補助制度|助成制度|支援制度")
# 制度そのものではないページ（結果発表・入札・お知らせ）や、終了済みのものは除く
DROP_RE = re.compile(
    # 「公募終了」のように助詞の無い書き方も落とす。2026-12-24まで「公募を終了」しか
    # 見ておらず、福岡県の入札ページ（公募終了）が3件すり抜けていた。
    r"(?:公募|募集|受付|申請|応募)(?:受付)?(?:は|を)?終了|終了しました|"
    r"採択結果|選定結果|審査結果|交付決定|結果について|結果の公表|一次公募の結果|"
    r"企画提案|プロポーザル|業務委託|入札|見積(?:合わせ|依頼)|指名competitive|"
    r"要望調査|意向調査|アンケート|説明会|セミナー|研修会の開催|相談会|"
    r"法の改正|法改正|改正されました|創設されました|お知らせ$|"
    r"報告記事|質問と回答|Ｑ＆Ａ|Q&A|よくある質問|見直し|交付要綱|実施要領|取扱要領|"
    r"様式|記入例|手引き|過去の|平成\d+年度|一覧表|実績|検証|評価結果|"
    r"ガイドライン|適正化|交付規則|条例|規程|基本方針|パブリックコメント")

# 事業者向けでないもの（個人・世帯向けの福祉／医療）は除く
NG_RE = re.compile(r"予防接種|健診|検診|医療費|不妊|妊婦|乳幼児|就学|奨学|入学|通学|介護保険料|後期高齢|"
                   r"生活保護|障害年金|ひとり親|児童扶養|保育料|療育|自立支援|住宅リフォーム|住まい|"
                   r"アスリート|スポーツ少年|結婚新生活|移住支援金|生活困窮|高齢者|敬老|"
                   r"出産|子育て応援|医療的ケア|訪問介護|看護小規模|居宅介護|認知症|"
                   r"マンション|浄化槽|生垣|ブロック塀|チャイルドシート|不登校|"
                   r"障害者|障がい|相談支援事業所|移動支援|日中一時|放課後等デイ|"
                   r"予防接種|健康診査|がん検診|骨髄|献血|ワクチン")
SKIP_EXT = re.compile(r"\.(pdf|docx?|xlsx?|pptx?|zip|jpe?g|png|gif|svg|mp4|csv)(\?|$)", re.I)


def fetch(url, timeout=25, tries=3):
    """並列実行では一時的な接続失敗が起きるので、少し待って retry する。"""
    for i in range(tries):
        try:
            return _fetch_once(url, timeout)
        except urllib.error.HTTPError:
            raise                      # 404 等は retry しない
        except Exception:
            if i == tries - 1:
                raise
            time.sleep(1.2 * (i + 1))


# 中間CAを送ってこないサーバ向けに、足りない1枚を補って検証するための文脈。
# host -> SSLContext（補えた）/ None（補えなかった）
_AIA_CTX = {}
_AIA_LOCK = threading.Lock()

# 証明書(DER)の中に素のASCIIで入っている caIssuers の在り処。
# ASN.1 を解かずに拾っているが、拾った1枚で検証が通ることを必ず確かめてから使う。
_AIA_URL = re.compile(rb"https?://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+?\.(?:crt|cer|der|p7c)")


def _aia_context(host, port=443, timeout=15):
    """中間CAを送ってこないサーバのために、AIA から中間CAを取って文脈を作る。

    直方市 www.city.nogata.fukuoka.jp は中間CA（GeoTrust TLS RSA CA G1）を
    送ってこない。macOS やブラウザは証明書の AIA を見て足りない1枚を自分で
    取りに行くので手元では繋がるが、Linux の OpenSSL はそれをしない。
    そのため GitHub Actions でだけ「トップ取得失敗 URLError」になり、
    「0件なら前回を残す」規則で古いデータが据え置かれていた。

    検証は切らない。足りない1枚を補ったうえで、ふつうに検証する。
    補っても検証が通らなければ None を返し、呼び出し側は元の失敗のままにする。
    """
    with _AIA_LOCK:
        if host in _AIA_CTX:
            return _AIA_CTX[host]
    ctx = None
    try:
        # 検証なしで繋いで、サーバの証明書そのものを手に入れる。
        # ここで取るのは「次にどこへ取りに行けばよいか」だけで、信用はしない。
        bare = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        bare.check_hostname = False
        bare.verify_mode = ssl.CERT_NONE
        with socket.create_connection((host, port), timeout) as sock:
            with bare.wrap_socket(sock, server_hostname=host) as tls:
                der = tls.getpeercert(binary_form=True)
        m = _AIA_URL.search(der or b"")
        if m:
            u = m.group(0).decode("ascii")
            req = urllib.request.Request(u, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read(200_000)
            pem = raw.decode("ascii") if raw.lstrip()[:1] == b"-" else ssl.DER_cert_to_PEM_cert(raw)
            cand = ssl.create_default_context()
            cand.load_verify_locations(cadata=pem)
            # 補った1枚で本当に検証が通るか、ここで確かめる。通らなければ使わない。
            with socket.create_connection((host, port), timeout) as sock:
                with cand.wrap_socket(sock, server_hostname=host):
                    pass
            ctx = cand
    except Exception:
        ctx = None
    with _AIA_LOCK:
        _AIA_CTX[host] = ctx
    return ctx


def _fetch_once(url, timeout=25):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "text/html,*/*"})
    try:
        return _open(req, timeout, None)
    except urllib.error.URLError as e:
        if not isinstance(getattr(e, "reason", None), ssl.SSLCertVerificationError):
            raise
        ctx = _aia_context(urllib.parse.urlsplit(url).hostname or "")
        if ctx is None:
            raise
        return _open(req, timeout, ctx)


def _open(req, timeout, ctx):
    with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
        raw = r.read(1_500_000)
        if raw[:2] == b"\x1f\x8b":
            raw = gzip.decompress(raw)
        ct = r.headers.get("Content-Type", "")
        enc = None
        m = re.search(r"charset=([\w-]+)", ct, re.I)
        if m: enc = m.group(1)
        if not enc:
            m = re.search(rb'charset=["\']?([\w-]+)', raw[:3000], re.I)
            if m: enc = m.group(1).decode("ascii", "ignore")
        for e in filter(None, [enc, "utf-8", "cp932", "euc-jp"]):
            try:
                return r.geturl(), raw.decode(e)
            except (UnicodeDecodeError, LookupError):
                continue
        return r.geturl(), raw.decode("utf-8", "ignore")


def robots_disallow(base):
    try:
        _, t = fetch(urllib.parse.urljoin(base, "/robots.txt"), 15)
        if "<html" in t[:400].lower():
            return []
        rules, active = [], False
        for line in t.splitlines():
            line = line.split("#")[0].strip()
            if not line: continue
            k, _, v = line.partition(":")
            k, v = k.strip().lower(), v.strip()
            if k == "user-agent":
                active = v == "*"
            elif k == "disallow" and active and v:
                rules.append(v)
        return rules
    except Exception:
        return []


def blocked(path, rules):
    return any(path.startswith(r) for r in rules)


def text_of(h):
    h = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", h, flags=re.S | re.I)
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", h))).strip()


def page_h1(h):
    m = re.search(r"<h1[^>]*>(.*?)</h1>", h, re.S | re.I)
    if not m: return ""
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(1)))).strip()[:120]


def page_title(h):
    """<title> から制度名らしい部分を取り出す。

    自治体サイトは「久留米市：制度名」と「鹿児島県／制度名」の両方があり、
    区切りの先頭を採ると自治体名だけになってしまう。最も長い断片を採る。
    """
    m = re.search(r"<title[^>]*>(.*?)</title>", h, re.S | re.I)
    if not m: return ""
    t = html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(1)))).strip()
    parts = [x.strip() for x in re.split(r"\s*[|｜/／：:–—]\s*|\s+-\s+", t) if x.strip()]
    if len(parts) <= 1:
        return t
    return max(parts, key=len)


Z2H = str.maketrans("０１２３４５６７８９．，", "0123456789.,")
UNIT = {"億円": 100_000_000, "万円": 10_000, "千円": 1_000, "円": 1}

# 金額の書き方。「17万6,000円」「1万8千円」「633万3千円」のように位ごとに
# 分けて書くことが多いので、億・万・千・円をまとめて1つの金額として読む。
#
# ⚠️ もとは ([0-9,]+)\s*(億円|万円|千円|円) だったため、末尾の桁だけを拾っていた。
#    「上限額1万8千円」→8,000円、「17万6,000円」→6,000円、
#    「633万3千円」→3,000円、「月13万7,500円」→7,500円。
#    1万円未満の金額92件を調べたところ、16件がこれだった（2026-12-16）。
#    1万円以上でも起きるので、表示側で伏せても直らない。
_N = r"[0-9０-９][0-9０-９,，]*(?:[.．][0-9０-９]+)?"
# 億・万・千はそれぞれ任意。最後に単位なしの数（「6,000」円の部分）が来てもよい。
# 全部欠けることは無いよう、使う側で中身があるか確かめる。
_AMT = (rf"(?:({_N})\s*億)?(?:({_N})\s*万)?(?:({_N})\s*千)?(?:({_N}))?\s*円")

# 金額：キーワードが前に来る書き方と、後ろに来る書き方の両方を拾う
A_PRE = re.compile(r"(?:上限|限度額|補助上限|助成上限|補助額|助成額|交付額|給付額|奨励金額|"
                   r"補助金額|助成金額|支給額|最大)[^。\n]{0,16}?" + _AMT)
A_POST = re.compile(_AMT + r"[^。\n]{0,8}?(?:を上限|が上限|を限度|以内|まで)")
# 「100万円以上の経費」のような下限・条件は金額として採らない。
# 保険料・参加費などは、補助の上限ではなく対象経費の内訳として書かれている
# （平戸市「参加費36,000円および保険料800円を上限とする」を上限800円にしていた）。
A_BAD = re.compile(r"(?:以上|超|未満|収入|売上|所得|資本金|人口|世帯|"
                   r"保険料|参加費|会費|入会費|年会費|月会費|負担額|納入価格|自己負担|"
                   # 住民が払う金額。補助の上限ではない。
                   #   苓北町「生活支援事業 利用料 1日 4,950円」
                   #   小城市「ファミサポ 利用料金（1時間あたり）400円」
                   r"利用料|"
                   # 支援額の計算例。福岡県のLPガスで
                   # 「消費者への請求額：7,000円×1.1倍＝7,700円」を上限にしていた。
                   r"請求額|"
                   # 「最低賃金の差額が30円以内であること」は応募の条件。
                   # みやま市の業務改善助成金を上限30円にしていた。
                   r"差額)")

# 金額のすぐ後ろに出たら、それは補助の上限ではないと分かる語。
# A_BAD は数字の手前しか見ないので拾えない。
# うるま市「一人一日当たり最大2,750円の保護者負担額がかかります」。
A_BAD_AFTER = re.compile(r"^[^。\n]{0,8}?(?:負担額|自己負担|保護者負担|利用料|の料金)")

# 数字の直後がこれらなら、上限ではなく対象の条件。
# 福岡県の宿泊事業者向け補助金で「30円以上60円未満の賃上げを行う場合」の30を
# 補助上限にしていた。A_BAD は数字の手前しか見ないので拾えていなかった。
# 「1,000円未満切り捨て」「助成額の1円未満は切り捨て」といった端数処理も
# ここで落ちる（奄美市・直方市・鹿島市ほか）。
A_AFTER_BAD = re.compile(r"^\s*(?:以上|超|を超|未満)")

# 保険の賠償限度額は補助金ではない。指宿市「共生・協働支援事業(市民活動補償制度)」の
# 「1事故につき3億円」を補助上限として拾い、全体の高額2位に並んでいた。
# 実在ページ321件に当てたところ「賠償」が出てくるのは2件だけで、
# もう1件（肝付町）は応募条件「PL保険に加入していること」の中にあって
# 金額からは離れている。だから数字のすぐ手前だけを見る。
A_INSURANCE = re.compile(r"賠償")

# 「◯◯円を超える補助金の交付はできません」のように、超過分を明確に断る書き方。
# これは条件ではなく上限そのもの。
_CAP_DENY = re.compile(r"を?超える?[^。\n]{0,14}?"
                       r"(?:でき(?:ませ|な)ん?|しません|いたしません|交付しない|対象外)")

# 単価は上限ではない。
#   佐賀市「奨励金額 1キログラム当たり 3円」          → 3円
#   長崎市「補助額 稲わら1kgにつき7円以内」            → 7円
#   国富町「補助金額 1人1泊につき500円」              → 500円
#     ※国富町は直後に「(1団体上限5万円)」と本当の上限が書いてある。
#       単価を飛ばせば、そちらを拾える。
#   小城市「有料ボランティア：1時間 600円から800円まで」→ 600円
#
# ⚠️ 「あたり」「につき」だけで判定してはいけない。
#    「1事業あたり10万円」（長与町）「1件当たり100万円を上限とする」（対馬市）は
#    申請1件あたりの上限で、これは正しい補助上限。最初それで両方落としていた。
#    分かれ目は単位のほうで、重さ・体積・長さ・面積・時間・頭数など
#    「数えると金額が増える単位」のときだけ単価とみなす。
#    件・事業・人・世帯・団体・社のような申請の数え方は上限として残す。
A_UNIT = re.compile(
    r"[0-9０-９]\s*(?:kg|ｋｇ|キログラム|g|ｇ|t|トン|リットル|ℓ|L|ｍ|m|㎡|平方メートル|"
    r"ha|a|アール|坪|畳|時間|分|泊|食|杯|頭|羽|匹|尾|株|本|枚|箱|袋|缶)"
    r"\s*(?:あたり|当たり|当り|につき|ごとに|毎)?\s*$")

RATE = re.compile(r"(?:補助率|助成率|補助割合|交付率)[^。\n]{0,12}?"
                  r"([0-9０-９]{1,2}\s*/\s*[0-9０-９]{1,2}|[0-9０-９]{1,3}分の[0-9０-９]{1,3}|"
                  r"[0-9０-９]{1,3}\s*[%％]|定額|全額)")
RATE2 = re.compile(r"(?:経費の|費用の|額の|対象経費に)\s*"
                   r"([0-9０-９]{1,3}分の[0-9０-９]{1,3}|[0-9０-９]{1,2}\s*/\s*[0-9０-９]{1,2}|"
                   r"[0-9０-９]{1,3}\s*[%％])")
RATE3 = re.compile(r"([0-9０-９]{1,3}分の[0-9０-９]{1,3}|[0-9０-９]{1,2}\s*/\s*[0-9０-９]{1,2}|"
                   r"[0-9０-９]{1,3}\s*[%％])\s*(?:以内|相当|を補助|を助成|を交付)")

_D_WA = r"令和\s*([0-9０-９元]{1,2})\s*年\s*([0-9０-９]{1,2})\s*月\s*([0-9０-９]{1,2})\s*日"
_D_AD = r"(20[0-9０-９]{2})\s*年\s*([0-9０-９]{1,2})\s*月\s*([0-9０-９]{1,2})\s*日"
_AFTER = r"[^。\n]{0,16}?(?:まで|必着|締切|締め切|消印|期限)"
_BEFORE = r"(?:締切|締め切|申請期限|提出期限|受付期限|応募期限|期限|まで)[^。\n]{0,12}?"
DEAD_PATS = [(re.compile(_D_WA + _AFTER), True), (re.compile(_D_AD + _AFTER), False),
             (re.compile(_BEFORE + "(?:" + _D_WA + ")"), True),
             (re.compile(_BEFORE + "(?:" + _D_AD + ")"), False)]
# 「令和8年4月1日から令和9年3月31日まで」は後ろの日付が締切
DEAD_RANGE = re.compile(_D_WA + r"[^。\n]{0,4}?から[^。\n]{0,4}?" + _D_WA)

# 「申請受付期間　令和8年7月27日（月曜日）～令和9年2月26日」の形。
#
# DEAD_RANGE は「から」しか見ておらず、間も4文字しか空けていないので、
# 「～」で結んだ書き方と、日付のうしろの「（月曜日）」をまたげない。
# 自治体ページではこの書き方が普通にあり、2026-12-18 に調べたところ
# 締切なし2,126件のうち約2%がこれだった（那覇市の高度IT資格取得等支援
# 事業は令和8年12月28日が締切なのに未確認として出ていた）。
#
# DEAD_RANGE と違って「申請／受付／募集／応募」＋「期間」を先に要求する。
# 日付2つを「～」で結んだだけの形まで拾うと、事業実施期間や更新履歴まで
# 締切にしてしまうため。期間の終わり＝締切と言えるのは、申請の期間だと
# ページ自身が書いている場合だけ。
_D_ANY = ("(?:" + _D_WA.replace("(", "(?:") + "|" + _D_AD.replace("(", "(?:") + ")")
# 「2次募集：…」「第２期：…」のように、期間の語がページの先頭に一度しか
# 出ず、回ごとの見出しだけが並ぶ書き方があるので、回次も入口にする。
_KIKAN_HEAD = (r"(?:(?:申請|受付|募集|応募|交付申請)(?:受付)?期間"
               r"|[0-9０-９一二三四五六七八九]{1,2}次(?:募集|申請|受付)"
               r"|第[0-9０-９一二三四五六七八九]{1,2}期|前期|後期)")
_KIKAN = (_KIKAN_HEAD + r"[^。\n]{0,24}?" + _D_ANY
          + r"[^。\n]{0,14}?(?:～|〜|~|から|－)[^。\n]{0,14}?")
DEAD_KIKAN = [(re.compile(_KIKAN + _D_WA), True), (re.compile(_KIKAN + _D_AD), False)]

# 申請の締切ではない期間を締切として拾わないための文脈語。
#
# 自治体ページには「事業実施期間：令和8年4月1日から令和9年3月31日まで」のような
# 書き方が多く、DEAD_RANGE はこの後ろの日付を締切として採ってしまう。実際、
# 鹿児島の556件のうち締切を取れた132件で最も多いのが「令和9年3月31日」＝年度末で、
# これは申請の締切ではなく事業実施期間の終わりだった（2026-12-13 に外部から指摘）。
#
# 日付の直前16文字にこれらが出ていたら、その日付は申請の締切ではないとみなす。
# text_of() が改行を空白に潰すので、表のラベルと値も同じ1行として見える。
# 16文字にしているのは、「補助対象経費の支払が完了した後、申請期限は…」のように
# 遠くにある語を巻き込まないため。ラベルは「補助事業の実施期間：」程度の長さに収まる。
DEAD_BAD = re.compile(
    r"(?:事業|補助事業|補助対象|交付対象|助成対象|対象|実施|工事|契約|設置|改修|"
    r"取得|購入|支払|利用|使用|雇用|在籍|賃借|営業|滞在|開設|運営|交付|執行|"
    r"繰越|検査|完了|精算|請求|保育|居住|定住|勤務)\s*(?:の)?\s*期間"
    r"|対象(?:と(?:な|す)る|期間|経費|工事|事業)"
    r"|実績報告|完了実績|完了報告|交付決定|事業完了|年度内|会計年度")

CONTACT = re.compile(r"(?:お問い合わせ|問い合わせ|問合せ|担当)[^。\n]{0,6}?"
                     r"([一-龥ぁ-んァ-ヶ]{2,12}(?:課|室|部|センター|局|係))")


def _num(s):
    if s is None:
        return None
    try:
        return float(str(s).translate(Z2H).replace(",", ""))
    except ValueError:
        return None


def to_yen(m):
    """_AMT の4つの組（億・万・千・端数）を足して円にする。
    「17万6,000円」= 17万 + 6,000 = 176,000。
    「1万8千円」= 1万 + 8千 = 18,000。"""
    oku, man, sen, en = (_num(m.group(i)) for i in range(1, 5))
    if oku is None and man is None and sen is None and en is None:
        return 0
    return int((oku or 0) * 100_000_000 + (man or 0) * 10_000
               + (sen or 0) * 1_000 + (en or 0))


def _amount_ok(t, m, keyword_first):
    """その数字を補助上限として採ってよいか。

    keyword_first は A_PRE（「上限 100万円」のようにキーワードが先）かどうか。
    A_PRE では m.start() がキーワードの位置なので、その手前18文字に A_BAD を
    当ててはいけない。高森町「10万円以上の補助対象経費の2分の1（補助上限10万円）」で
    手前の「以上」に引っかかり、正しい上限10万円を落としていた。
    もとのコードが A_BAD を A_POST だけに当てていたのは、これが理由。
    """
    if not keyword_first and A_BAD.search(t[max(0, m.start() - 18):m.start()]):
        return False
    # 数字そのものの手前を見る。A_PRE はキーワードから始まるので位置を取り直す。
    # 数字そのものの開始位置。億→万→千→端数のうち、最初に中身がある組。
    first = next((i for i in range(1, 5) if m.group(i) is not None), None)
    if first is None:
        return False
    num_at = m.start(first)
    if A_INSURANCE.search(t[max(0, num_at - 30):num_at]):
        return False
    if A_UNIT.search(t[max(0, num_at - 14):num_at]):
        return False
    if A_BAD_AFTER.search(t[m.end():m.end() + 14]):
        return False
    if A_AFTER_BAD.search(t[m.end():m.end() + 6]):
        # ただし「30万円を超える場合は、30万円」は上限の言い方。
        # 同じ金額がすぐ後ろにもう一度出てくるなら、条件ではなく上限と見る。
        # 熊本市「市の助成額が30万円を超える場合は、30万円」を落としていた。
        # 金額の部分だけを取り出して比べる。A_PRE では m.group(0) に
        # キーワードまで入ってしまい、直方市「補助上限額である30万円を
        # 超える場合は、30万円」の正しい上限30万円を落としていた。
        same = t[num_at:m.end()].strip()
        if same and same in t[m.end():m.end() + 30]:
            return True
        # 「30万円を超える補助金の交付はできません」は上限の言い方。
        # はっきり断っている場合だけに限る。キャッシュした292ページで
        # 「…円を超え」は9回出るが、この形に当たるのは直方市
        # 「賑わいづくり事業費補助金制度」の1件だけで、
        # 「所得が600万円を超えた場合」のような条件文は拾わない。
        if _CAP_DENY.search(t[m.end():m.end() + 24]):
            return True
        return False
    return True


# 単価のすぐ後ろに本当の上限が書いてある書き方。
#   阿久根市「1泊1人当たり1,000円（上限20万円）」
#   いちき串木野市「1,000円を乗じて得た額とし、1回につき10万円を限度とする」
#   直方市「1,500円×年間延利用人数※上限額80万円」
#   唐津市「日額1,500円、月額上限30,000円」
# 「1人あたり」「1泊」のような数え方は A_UNIT では落とせない
# （「1件当たり100万円を上限」のような正しい上限と区別できないため）。
# そこで、採った金額の直後に上限の言い方＋もっと大きい金額があれば、
# そちらを本当の上限とみなす。
_CAP_AFTER = re.compile(r"(?:上限|限度)[^。\n]{0,10}?" + _AMT)
_CAP_POST = re.compile(_AMT + r"[^。\n]{0,8}?(?:を上限|が上限|を限度)")

# 採った金額が単価だと分かる手がかり。数字の手前か、金額のすぐ後ろに出る。
#
# ⚠️ この手がかりを求めずに「直後の上限」を採ると、枠や対象が違うだけの
#    別の上限まで拾ってしまう。実際に当てたところ
#      大分県「【通常枠】30万円以内…【賃上げ枠】40万円以内」
#      飯塚市「上限額15万円／件・年…2戸以上で申請の場合…上限額30万円」
#      柳川市「上限10万円（商工会および商工会議所は上限20万円）」
#      上峰町「太陽光…上限250万円…蓄電池…上限265万円」
#      対馬市「上限450万円…事業拡大…上限1,200万円」
#      阿蘇市「限度額15万円（国内）…最高限度額35万円（国外）」
#      大崎町「電気柵150,000円…ワイヤーメッシュ柵250,000円」
#    が全部いちばん大きい額に化けた。どれも最初の額が正しい。
_UNIT_HINT_BEFORE = re.compile(r"(?:あたり|当たり|当り|につき|日額|月額|延べ|延)"
                               r"[^。\n]{0,8}$")
_UNIT_HINT_AFTER = re.compile(r"^[^。\n]{0,6}?(?:[×✕]|を乗じ|に乗じ)")


def _real_cap(t, m, v, num_at):
    """単価を採ってしまったとき、直後に書かれた本当の上限に差し替える。

    単価だと分かるときだけ働く。「1kWあたり5万円（1,000万円を上限）」の
    5万円や、「延べ宿泊者数×1,000円（上限20万円）」の1,000円を、
    本当の上限に差し替えるため。
    """
    after = t[m.end():m.end() + 40]
    if not (_UNIT_HINT_BEFORE.search(t[max(0, num_at - 20):num_at])
            or _UNIT_HINT_AFTER.search(after)):
        return v
    caps = [to_yen(c) for c in (_CAP_AFTER.search(after), _CAP_POST.search(after)) if c]
    cap = max(caps) if caps else 0
    return cap if cap > v else v


def find_amount(t):
    """キーワードに紐づく最初の金額を採る。最大値を採ると対象経費の下限を拾ってしまう。

    単価・端数処理・対象の条件は上限ではないので飛ばす。飛ばして次を見るために
    A_PRE も finditer にした（国富町のように、単価の直後に本当の上限が
    書かれていることがある）。
    """
    for rx, kf in ((A_PRE, True), (A_POST, False)):
        for m in rx.finditer(t):
            if not _amount_ok(t, m, kf): continue
            v = to_yen(m)
            if not v: continue
            first = next(i for i in range(1, 5) if m.group(i) is not None)
            return _real_cap(t, m, v, m.start(first))
    return 0


def find_rate(t):
    m = RATE.search(t) or RATE2.search(t) or RATE3.search(t)
    return re.sub(r"\s+", "", m.group(1).translate(Z2H)) if m else ""


def _mk_date(y, mo, da, wareki):
    y = str(y).translate(Z2H)
    y = 2018 + (1 if y == "元" else int(y)) if wareki else int(y)
    try:
        d = datetime.date(y, int(str(mo).translate(Z2H)), int(str(da).translate(Z2H)))
    except ValueError:
        return ""
    return f"令和{d.year - 2018}年{d.month}月{d.day}日"


def _as_date(s):
    """「令和8年12月28日」を date にする。比較のためだけに使う。"""
    m = re.match(r"令和(\d+)年(\d+)月(\d+)日", s)
    if not m:
        return datetime.date(1900, 1, 1)
    try:
        return datetime.date(2018 + int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return datetime.date(1900, 1, 1)


def _is_bad_ctx(t, i):
    """日付の直前を見て、申請の締切ではない期間かどうかを判定する。"""
    return bool(DEAD_BAD.search(t[max(0, i - 16):i]))


def find_deadline(t):
    """本文から申請の締切を拾う。

    1件目で打ち切らず、文脈語に引っかかったものは飛ばして次の候補を見る。
    「事業実施期間：…令和9年3月31日まで」と「申請期限：令和8年12月26日」が
    同じページにある場合、前者を捨てて後者を採る必要があるため。
    """
    for m in DEAD_RANGE.finditer(t):
        if _is_bad_ctx(t, m.start()): continue
        s2 = _mk_date(m.group(4), m.group(5), m.group(6), True)
        if s2: return s2
    for pat, wareki in DEAD_PATS:
        for m in pat.finditer(t):
            if _is_bad_ctx(t, m.start()): continue
            s2 = _mk_date(m.group(1), m.group(2), m.group(3), wareki)
            if s2: return s2
    # 「申請受付期間 …～令和9年2月26日」。いちばん最後に見る。
    #
    # ⚠️ 先に見てはいけない。2026-12-18、理屈のうえでは「申請の期間だと
    #    明示されているぶん確か」なので先に見るようにしたが、実データ
    #    2,878件に当てたところ既存の締切を65件書き換え、うち30件が
    #    前倒しだった。前倒しは「締切切れ」として掲載から消えることを
    #    意味する。伊万里市「【延長します】中小企業DX・GX支援事業費補助金」が
    #    令和9年1月31日→令和8年11月30日、長崎市「【受付中_市内中小企業者
    #    対象】外国人材受入・定着促進補助金」が令和9年1月20日→令和8年11月30日。
    #    どちらも延長前や本文中の古い期間を拾っており、採ると受付中の制度が
    #    消える。締切が取れているページには触らせないこと。
    #
    # ⚠️ 見つけた順ではなく、いちばん後ろの日付を採る。2026-12-18、最初は
    #    最初に当たったものを返していたが、募集を何回かに分けるページで
    #    1次募集の締切を採ってしまい、まだ2次募集があるのに「締切切れ」
    #    として掲載から消える状態だった。
    #    鹿児島県「かごしまの稼ぐ力加速化総合補助金」は
    #    1次 令和8年5月28日～7月15日／2次 8月17日～10月5日 で、
    #    7月15日を採っていた。福岡県「新たな観光地域づくり補助金」も
    #    第1期 5月15日～6月15日／第2期 6月16日～7月16日 で同じ。
    cands = []
    for pat, wareki in DEAD_KIKAN:
        for m in pat.finditer(t):
            if _is_bad_ctx(t, m.start()): continue
            s2 = _mk_date(m.group(1), m.group(2), m.group(3), wareki)
            if s2: cands.append(s2)
    if cands:
        return max(cands, key=_as_date)
    return ""


HUB_TITLES = {"支援制度", "補助金", "助成金", "補助金・助成金", "各種支援制度", "支援策",
              "補助金一覧", "助成制度", "支援制度一覧", "補助制度", "事業者向け支援", "支援事業",
              "中小企業支援", "補助金等", "補助金・助成金一覧", "支援金", "給付金",
              "補助金を受けたい", "助成金を受けたい", "支援制度を知りたい"}
# 一覧・目次ページ、および国の制度をそのまま転載しているだけのページは除く
HUB_RE = re.compile(r"一覧|の紹介$|各種支援|まとめ$|リンク集")
RELAY_RE = re.compile(r"【(厚生労働省|経済産業省|中小企業庁|国土交通省|農林水産省|環境省|内閣府)】|"
                      r"^国の(補助金|支援)")

TAIL_RE = re.compile(r"(?:の(?:ご案内|案内|お知らせ)|について(?:のお知らせ)?|のページ|を実施します|"
                     r"を募集します|の募集について|のご紹介|します！?|しています)$")


def clean_title(t, muni):
    """「久留米市：〜」「福岡市 〜」のような自治体名の接頭辞・接尾辞を落とす。"""
    t = t.replace("\u3000", " ").strip()
    kept = t                                # 接頭辞を剥がす前の形（失敗時に戻す）
    for name in (muni, muni + "役所", muni + "ホームページ"):
        t = re.sub(r"^\s*" + re.escape(name) + r"\s*[：:｜|／/、　\-–—]*\s*", "", t).strip()
        t = re.sub(r"\s*[｜|／/・]\s*" + re.escape(name) + r"\s*$", "", t).strip()
    t = re.sub(r"\s{2,}", " ", t)
    kept = re.sub(r"\s{2,}", " ", kept)
    for _ in range(2):                      # 「〜のご案内」等の語尾は落とす
        t2 = TAIL_RE.sub("", t).strip("　 、。・")
        if t2 == t or len(t2) < 6: break
        t = t2
    # 「大分市への企業立地…」から接頭辞を剥がすと「への企業立地…」になってしまう。
    # 以前はここで捨てていたが、それでは制度ごと落ちる（「長崎県や国の産業支援制度」
    # 「岡垣町らしい商品を作りませんか」が消えていた）。自治体名を残した形に戻す。
    if re.match(r"^[へにをはがのでともやら、。]", t):
        for _ in range(2):
            k2 = TAIL_RE.sub("", kept).strip("　 、。・")
            if k2 == kept or len(k2) < 6: break
            kept = k2
        return "" if re.match(r"^[へにをはがのでともやら、。]", kept) else kept
    return t


def is_hub(t):
    return (t in HUB_TITLES or len(t) < 6 or bool(HUB_RE.search(t))
            or bool(RELAY_RE.search(t)) or bool(DROP_RE.search(t)))


# ページ本文の頭にはサイト共通のナビが入る。text_of はタグを外して全部を
# 1行に潰すだけなので、body[:110] をそのまま説明文にすると
# 「- 福岡県庁ホームページ ページの先頭です。メニューを飛ばして本文へ 検索エリアへ…」
# がそのまま入る。3,268件中324件にメニュー、295件にサイト名が混ざっていた。
#
# 最初はナビの決まり文句を並べて「その後ろから取る」方式にしたが、追いつかなかった。
# 自治体ごとに言い回しが違ううえ（本文へ／本文へ移動／本文へジャンプ／
# ヘッダーをスキップ／コンテンツにジャンプ…）、切った直後にまた別のナビが来る。
# 「本文へ移動」を「本文へ」で切ると「移動 ふりがなをつける…」が残る始末だった。
#
# ナビは短い項目の羅列で、本文は段落になっている。そこで平らにした文字列ではなく
# <p> から取ることにした。ある程度の長さがあってナビ語を含まない最初の段落を使う。
P_TAG = re.compile(r"<p[^>]*>(.*?)</p>", re.S | re.I)

# 段落に見えてもナビ・ユーティリティなら捨てる。
NAV_WORD = re.compile(
    r"ふりがな|文字サイズ|文字の大きさ|背景色|読み上げ|音声|スマートフォン版|"
    r"Foreign\s*Language|Select\s*Language|にジャンプ|をスキップ|スキップします|"
    r"ページの先頭|サイトマップ|検索エリア|生成AI検索|閲覧支援|ナビゲーション|"
    r"メニューを?飛ばして|エンターキーを押すと|現在の?位置|パンくず|"
    r"このページに関する|お問い合わせ先|担当課\s*[:：]|"
    # ページ下部の投票フォーム・著作権表示・サイト内検索の案内。
    # どれも段落なので本文と間違えて拾っていた（2026-12-16の巡回で15件）。
    #   宇土市「宇土市ホームページからフリーワード検索、人気のキーワードで…」×6
    #   大川市・筑前町「役に立った、見づらいなど…寄せられた意見などは…」
    #   本部町「本部町ホームページの一部または全部を改変し、無断使用することは…」
    #   中城村「お寄せいただいた評価はホームページ運営の参考と…」
    # 「アンケート」だけで弾くと、アンケート票を配る補助事業まで落ちるので使わない。
    r"フリーワード検索|キーワードで検索|アンケートフォーム|"
    r"寄せられた意見|お寄せいただいた|ご意見をお聞かせ|役に立った|見づらい|"
    r"ホームページの構成資料|ホームページ運営|"
    r"無断使用|無断転載|無断複製|著作権は|"
    r"LINEで送る|ツイート|Tweet|シェアする|"
    # ページ末尾の連絡先ブロック。段落になっているので本文と間違えて拾っていた。
    r"開庁時間|開館時間|受付時間|業務時間|執務時間|"
    r"電話\s*[:：]|TEL\s*[:：]|ファクス|ファックス|FAX\s*[:：]|"
    r"所在地\s*[:：]|法人番号|代表番号|"
    r"Copyright|All\s*Rights|&copy;|〒[0-9０-９]|"
    # 「PDF[^。]{0,8}(?:閲覧|表示|必要)」だけでは短すぎて、
    # 直方市「PDF形式のファイルをご覧いただく場合には、Acrobat Readerが必要です」を
    # 通していた。閲覧ソフトの案内は語そのもので落とす。
    r"Adobe|Acrobat|PDF形式|PDF[^。]{0,8}(?:閲覧|表示|必要)|ダウンロード[^。]{0,4}必要|"
    r"ブラウザ|JavaScript|Cookie|クッキー",
    # ⚠️ 大文字小文字を区別すると取りこぼす。沖縄県のページは
    #    「当ホームページではjavascriptを使用しています。」と小文字で書いており、
    #    これが58件そのまま説明文になっていた（2026-12-16の巡回で判明）。
    re.I)

# 残ってしまったナビの切れ端を落とすための目印。ここから後ろは捨てる。
EX_JUNK = re.compile(
    r"ページの先頭です|サイトマップ|生成AI検索|検索エリアへ|閲覧支援|文字サイズ|"
    r"音声読み上げ|背景色|ナビゲーション|このページに関するお問い合わせ|分類\s*でさがす|"
    # ページ本体が始まる合図。ここから後ろはナビの続きなので切る。
    r"ここから本文です|本文へジャンプ|ヘッダーをスキップ|Foreign\s*Language|アクセシビリティ|"
    r"\s?[-ー―｜|]\s?[^\s]{2,14}ホームページ")

# 「◯◯ホームページ｜」が先頭に付く形。EX_JUNK の最後の行は
# 「… ｜直方市公式ホームページ」のように後ろに付く形しか見ていなかったので、
# 直方市「直方市公式ホームページ｜保育実習生受入強化事業補助金のご案内 …」が
# そのまま説明文になっていた。剥がすと題名だけが残り、題名をなぞった説明文は
# 下の判定で落ちる。
EX_SITE_HEAD = re.compile(r"^[^\s｜|]{2,16}ホームページ\s*[｜|]\s*")
# 本文の頭に残る見出しラベル。「＞」で区切る自治体があるので区切り文字に入れる。
#   沖縄県「対象外事業＞ ※IT企業訪問…」 宗像市「概要＞ 宗像で創業…」
# ラベルを剥がすのは見栄えのためだけではない。剥がしたあとに「＞」が残るかどうかで、
# 本文（ラベル1つ）とパンくず（「＞」が何度も出る）を見分けられる。
EX_LABEL = re.compile(
    r"^(事業概要|制度概要|補助内容|支援内容|補助金額|補助対象経費|対象経費|"
    r"対象外事業|対象者|概要|目的|趣旨|内容|対象)\s*[\s：:>＞]\s*")


def _looks_like_menu(t):
    """パンくずやメニューの羅列なら True。

    語を並べて弾くやり方では追いつかないので、形で見る。
    パンくずは「ホーム > 暮らし > …」と区切り記号が入り、
    メニューは「くらし・手続 子育て・教育 文化・スポーツ …」のように
    句点が1つも無いまま短い項目が並ぶ。本文の段落はそうならない。
    """
    if re.search(r"[>＞»›]|\|\s", t):
        return True
    if "。" not in t and len(re.findall(r"\S+", t)) >= 5:
        return True
    return False


def _norm_ex(t):
    return re.sub(r"[\s　【】（）()\[\]・、。,．.／/－-]", "", t)


def clean_excerpt(e, title):
    """説明文からナビの切れ端と見出しの名残を落とす。残らなければ空にする。"""
    e = (e or "").strip()
    e = EX_SITE_HEAD.sub("", e)
    m = EX_JUNK.search(e)
    if m:
        e = e[:m.start()].strip()
    # 先頭のゴミだけ落とす。末尾の句点は文の一部なので残す。
    e = EX_LABEL.sub("", e).lstrip(" 　・、,。-ー―｜|").rstrip(" 　・、,-ー―｜|")
    if len(e) < 14:
        return ""
    # ラベルを剥がしてもメニューの形なら、本文ではなくパンくず。
    # 菊池市「対象 > 各種補助金・奨励金 > 小中学校のICT教育に関する補助金 …」、
    # 沖縄市「対象 > 組織案内 > 組織一覧 > … ツイート LINEで送る 更新日：…」は
    # 本文の文を拾う経路から来ていたので、段落の経路にしか無かったこの判定を
    # ここに移して両方に効かせる。
    if _looks_like_menu(e):
        return ""
    ne, nt = _norm_ex(e), _norm_ex(title or "")
    # 題名をなぞっただけの説明文は、読んでも情報が増えないので持たない。
    if nt and (ne.startswith(nt) or ne in nt) and len(ne) < len(nt) + 12:
        return ""
    return e


def first_paragraph(h, title):
    """ナビでない最初の段落を説明文にする。無ければ空。"""
    for m in P_TAG.finditer(h):
        t = text_of(m.group(1))
        if len(t) < 30 or NAV_WORD.search(t) or _looks_like_menu(t):
            continue
        e = clean_excerpt(t[:110], title)
        if e:
            return e
    return ""


# ページ自身が「終了しました」と書いている制度を見分ける。
#
# 2026-12-18 に締切なし2,126件から250件を実際に取得して調べたところ、
# 8%（全体で約170件）が自分のページに受付終了と書いてあるのに
# 「締切未確認」として申請できるかのように出ていた。
# 春日市「この補助金の申請期間は終了しました」、鹿児島県「令和8年度の
# 募集は終了しました」、飯塚市「観光イベント開催補助金（募集は終了しました）」。
#
# ⚠️ 終了の語だけで落とすと誤爆する。22件中3件がそうだった。
#    ・那覇市 高度IT資格取得等支援事業補助金
#      「申請受付期間 令和8年7月27日～令和8年12月28日 ※ただし、予算が
#      無くなり次第受付を終了。」→ 10日後が締切の生きた制度
#    ・鹿児島県・宮崎県のページは、横のメニューに並んだ別制度の
#      「【募集終了】…」を拾っていた
#    そのため「受付中・募集中の語が無い」ことを条件に足している。
ENDED_DONE = re.compile(r"終了(?:し|いたし)ました|終了済み?")
# 【受付終了】のような札。自分の見出しに付いていれば終了だが、本文の横に
# 並んでいるのは別制度の札なので、見出しのときだけ見る。
ENDED_TAG = re.compile(r"受付終了|募集終了|申請終了")
# 「予算額に達した場合は受付を終了します」の形。条件つきの予告であって、
# まだ終わっていない。
COND_RE = re.compile(r"場合")
# 「令和7年度受験分の…受付は終了しました」のように、終わったのが過去年度の
# 回だと書いてあるもの。制度そのものは続いていることが多い。
NENDO_RE = re.compile(r"令和\s*([0-9０-９元]{1,2})\s*年度")
ALIVE_RE = re.compile(r"受付中|募集中|受け付けています|受付けています|募集します|"
                      r"受付を開始|募集を開始|申請を受け付")


def looks_ended(t, title=""):
    """ページ自身が「もう終わった」と書いているか。

    ⚠️ いまは呼んでいない。2026-12-18、落ちる37件を全件目視したところ
       半数近くが誤爆だった。本文の「終了」が、そのページの制度ではなく
       横のお知らせ欄や一覧に並ぶ別制度のものを指している例が多い。
         ・鹿児島市 中小企業融資制度 ← 横の「ごみの収集※終了しました」
         ・三股町 省エネ診断促進 ← 隣に並ぶ浄化槽補助金の終了
         ・氷川町 雇用調整助成金特例措置 ← 「説明会は終了しました」
         ・熊本市 高校等進学支援金 ← 「通常申請は終了」だがこのページは
           家計急変分で受付中
         ・指宿市 みんなのまちづくり ← 枝番(2)だけが募集終了
       本文のどこに書いてあるかを見ずに語だけで判定する限り、この誤爆は
       消せない。横の欄や一覧を本文から切り離せるようになるまで使わない。
       消しても「締切未確認」として出るだけで、現状と変わらない。

    ⚠️ 語幹で「終了」を見てはいけない。2026-12-18、最初は
    「受付(?:は)?(?:を)?終了」で見ていたが、手元の310本文に当てたところ
    落ちる11件のうち6件が誤爆だった（別セッションの測定）。内訳は
    「予算額に達した場合は受付を終了します」という条件つきの予告が4件
    （益城町の雨水タンク・雨水浸透ます、大分市の小中学生スポーツ振興、
    石垣市の潜在看護師等再就職応援給付金）、横の一覧から別制度の
    【受付終了】を拾ったものが2件（嘉島町・基山町）。どれも生きている。

    そのため、
      ・完了形「終了しました」だけを見る。「終了します」は見ない
      ・直前に「場合」があれば条件つきなので見ない
      ・終わったのが過去年度だと書いてあれば見ない
      ・【受付終了】の札は、本文ではなく見出しに付いているときだけ見る
    取りこぼすほうが、生きた制度を消すより害が小さい。落とさなければ
    「締切未確認」として出るだけで、いまと同じ状態にとどまる。
    """
    if ALIVE_RE.search(t):
        return False
    if ENDED_TAG.search(title or ""):
        return True
    _t = datetime.date.today()
    now_r = _t.year - 2018 - (1 if _t.month < 4 else 0)   # いまの年度（令和N年度）
    for m in ENDED_DONE.finditer(t):
        head = t[max(0, m.start() - 25):m.start()]
        if COND_RE.search(head):
            continue
        n = NENDO_RE.search(head)
        if n:
            g = n.group(1).translate(Z2H)
            try:
                if (1 if g == "元" else int(g)) < now_r:
                    continue                      # 過去年度の回が終わっただけ
            except ValueError:
                pass
        return True
    return False


def extract(url, h):
    body = text_of(h)
    rec = {"url": url, "title": page_title(h), "max": 0, "rate": "", "deadline": "", "dept": "",
           "excerpt": ""}
    rec["max"] = find_amount(body)
    rec["rate"] = find_rate(body)
    rec["deadline"] = find_deadline(body)
    m = CONTACT.search(body)
    if m: rec["dept"] = m.group(1)
    # 事実の要約だけを短く保持する（本文の複製はしない）
    for m in re.finditer(r"(?:目的|概要|趣旨|対象)[^。]{6,90}。", body):
        if NAV_WORD.search(m.group(0)):
            continue
        rec["excerpt"] = clean_excerpt(m.group(0)[:110], rec["title"])
        if rec["excerpt"]:
            break
    if not rec["excerpt"]:
        rec["excerpt"] = first_paragraph(h, rec["title"])
    # 題名だけでは住民向けに見える制度を、本文の対象者欄で救うための印。
    # 2026-12-16、嘉麻市・山都町・多良木町の防犯カメラ補助と益城町の雨水2件が
    # 「防犯カメラ」「雨水」という語だけで落ちていた（本文は「事業者または地域団体」
    # 「町内に事業所が所在する法人」）。判定は muni_filter.body_says_business に置く。
    # ここで取るのは巡回時の1回だけ。合流の再確認も extract を通るので同じ印が付く。
    rec["biz_body"] = muni_filter.body_says_business(body, rec["title"])
    return rec


# ---------------------------------------------------------------- 既知の置き場
# 自治体サイトは、ナビのパスと実際の置き場が別系統のことがある。
# 福岡市はトップの「環境・ごみ・リサイクル」が /lifeinformation/kankyou-gomi-recycle/
# を指すのに、事業所向けの省エネ補助金は /kankyo/j-suishin/（環境局）にある。
# 入口はトップページのリンク文字から作るので、この二重構造には構造的に届かない。
# ENTRY_RE に「環境|医療|福祉」等を足しても範囲外31件のうち入るのは1件だけ、と
# 実測で確認済み（2026-12-17）。拾えるのはナビ側のパスだけだからである。
#
# そこで、すでに保存してある制度のURLそのものを区画として使う。
# 一つ抜き検証（その1件を知らない状態で、残りのURLから作った区画で届くか）では
# 31件中24件が届いた。福岡市は8/8、飯塚市3/3、菊池市1/1。循環はしていない。
#
# 置き場そのものではなく「1段上」を使う。/article/view/1222/ のように記事1本ずつ
# 別フォルダのサイトで、区画が記事1本ぶんにしかならないのを避けるため。
# 1段上げると共通の親にまとまるので、効果が上がって区画数はむしろ減る
# （菊池市 12区画→6区画、福岡市 23→19）。2段上げても+1件しか増えない。
_KNOWN_CACHE = None


def known_prefixes(muni_name, host):
    """data/municipal.json に入っている、その自治体の制度URLから区画を作る。"""
    global _KNOWN_CACHE
    if _KNOWN_CACHE is None:
        # ⚠️ 組み立て終わってから _KNOWN_CACHE へ入れること。
        #    空の辞書を先に代入してから埋めると、4並列（workers=4）の他スレッドが
        #    「None ではない」を見て読み込みを飛ばし、空か途中の辞書を受け取る。
        #    2,882件のJSONを読むのに数十〜数百ミリ秒かかり、4スレッドはトップ
        #    ページ取得のあとほぼ同時にここへ来るので、その窓に入る自治体が出る。
        #    例外も出ずログにも残らないまま、シャードごとに先頭の数自治体で
        #    区画が足されない。福岡県シャードの先頭が福岡市なら、まさにこの修正を
        #    入れた自治体で効かなくなる。代入は不可分なので、下の形なら
        #    2スレッドが同時に読んでも同じ完全な辞書ができるだけで実害がない。
        tmp = {}
        try:
            with open(os.path.join(ROOT, "data", "municipal.json"), encoding="utf-8") as f:
                d = json.load(f)
            for r in (d if isinstance(d, list) else d.get("records", [])):
                m = r.get("muni")
                u = r.get("url", "")
                if not m or not u:
                    continue
                tmp.setdefault(m, []).append(u)
        except Exception as e:
            print(f"    既知URLの読み込みに失敗（区画は入口だけで作る）: {type(e).__name__}", flush=True)
            tmp = {}
        _KNOWN_CACHE = tmp
    out = set()
    for u in _KNOWN_CACHE.get(muni_name, []):
        q = urllib.parse.urlparse(u)
        if q.netloc != host:
            continue
        d = q.path if q.path.endswith("/") else q.path.rsplit("/", 1)[0] + "/"
        parent = d.rstrip("/").rsplit("/", 1)[0] + "/"
        # "/" まで戻ったものは使わない。サイト全体に広げるのと同じになってしまう。
        if len(parent) > 1:
            out.add(parent)
    return out


def harvest(pref, name, base, cache, force_whole=False):
    try:
        start, home = fetch(base, 30)
    except Exception as e:
        print(f"  ! {name}: トップ取得失敗 {type(e).__name__}", flush=True)
        return []
    # 転送先のホストを基準にする。
    # ここを base から取ると、別ドメインへ転送している自治体のリンクが
    # すべてホスト不一致で捨てられ、1ページだけ見て0件になる。
    # 実際 伊万里市（city.imari.saga.jp → city.imari.lg.jp）が0件だった。
    host = urllib.parse.urlparse(start).netloc
    if host != urllib.parse.urlparse(base).netloc:
        print(f"    {name}: 転送 {urllib.parse.urlparse(base).netloc} → {host}", flush=True)
    rules = robots_disallow(start)

    def links(src_url, h):
        out = []
        for m in re.finditer(r'<a\s[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', h, re.S | re.I):
            href, txt = m.group(1), html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", m.group(2)))).strip()
            if not href or href.startswith(("#", "\uff03", "javascript:", "mailto:", "tel:")): continue
            u = join_url(src_url, href)
            if not u: continue
            p = urllib.parse.urlparse(u)
            if p.netloc != host or p.scheme not in ("http", "https"): continue
            if SKIP_EXT.search(p.path) or blocked(p.path, rules): continue
            out.append((u, txt))
        return out

    all_links = links(start, home)
    seeds = [u for u, t in all_links if ENTRY_RE.search(t) and len(t) <= 30]
    # リンク文字が画像のみのサイト向けに、title / alt 属性も拾う
    if len(seeds) < 2:
        for m in re.finditer(r'<a\s[^>]*href=["\']([^"\']+)["\'][^>]*>', home, re.I):
            tag = m.group(0)
            at = " ".join(re.findall(r'(?:title|alt|aria-label)=["\']([^"\']{2,30})["\']', tag, re.I))
            if at and ENTRY_RE.search(at):
                u2 = join_url(start, m.group(1))
                if u2 and urllib.parse.urlparse(u2).netloc == host:
                    seeds.append(u2)
    seeds = list(dict.fromkeys(seeds))
    # 入口が少ない小規模自治体は、事業者向けの区画が浅く名前も揃っていない。
    # 2件以下ならサイト全体を対象にする（タイトルで絞るので精度は保てる）。
    whole_site = force_whole or len(seeds) < 6
    if not seeds:
        seeds = [start]
    if whole_site and start not in seeds:
        seeds = [start] + seeds
    if force_whole:
        seeds = [start]
    # 巡回はシード配下に限定する。これをしないと住宅・福祉など無関係な区画へ流れ出す
    prefixes = []
    for u in seeds:
        path = urllib.parse.urlparse(u).path
        prefixes.append(path if path.endswith("/") else path.rsplit("/", 1)[0] + "/")
    # ルート直下に入口があるサイトは、記事が /kiji0035908/ のように1本ずつ
    # 別フォルダに置かれた平坦な構造なので、区画で絞ると巡回がほぼ進まない。
    #
    # ⚠️ 2026-12-16 の点検で判明。菊陽町は入口8件のうち7件が /list00104.html の
    #    ようなルート直下で、その区画は "/" になるが下の len(p) > 1 で捨てられる。
    #    全部捨てられれば not prefixes でサイト全体に戻るのに、たまたま
    #    /kiji0035908/index.html が1件あったため prefixes が空にならず、
    #    巡回範囲が「記事1本のフォルダ」まで縮んだ。保存13件のうち範囲に入る
    #    ものは0件で、13ページで打ち切り（上限240）。拾えた5件は、リンク文字に
    #    補助金等があれば範囲外も追う下の例外に助けられただけ。
    #    入口が6件以上あると whole_site にもならないので、入口が多いサイトほど
    #    範囲が狭くなるという逆転が起きていた。
    flat_site = any(p == "/" for p in prefixes)
    prefixes = sorted(set(p for p in prefixes if len(p) > 1))
    if whole_site or flat_site or not prefixes:
        prefixes = ["/"]
    else:
        # すでに制度が見つかっている置き場を区画に足す（known_prefixes を参照）。
        # prefixes に足す。seeds に足すと len(seeds) < 6 の判定が狂い、
        # 保存データが多い自治体ほど whole_site から外れてしまう。
        _kn = known_prefixes(name, host)
        if _kn:
            prefixes = sorted(set(prefixes) | _kn)

    def in_scope(u):
        p = urllib.parse.urlparse(u).path
        return any(p.startswith(x) for x in prefixes)

    seen, queue, found, fetched = set([start]), [], [], 0
    # done は取得済み。繰り上げで同じURLがキューに二度積まれうるので、
    # 取得そのものは1回に抑える。hot_seen は繰り上げ済みの印。
    done, hot_seen = set(), set()
    for u in seeds:
        queue.append((u, 0)); seen.add(u)
    print(f"  {name}: 入口 {len(queue)}件 / 巡回範囲 {len(prefixes)}区画", flush=True)

    while queue and fetched < MAX_PAGES:
        u, d = queue.pop(0)
        if u in done:
            continue
        done.add(u)
        with CACHE_LOCK:
            cached = cache.get(u)
        h = None
        if cached is not None and "l" in cached:
            title = cached.get("t", "")
            outlinks = [tuple(x) for x in cached.get("l", [])]
        else:
            try:
                fin, h = fetch(u, 20)
                fetched += 1
                time.sleep(DELAY)
            except Exception:
                with CACHE_LOCK:
                    cache[u] = {"t": ""}
                continue
            title = page_title(h)
            h1 = page_h1(h)
            # <title> が「鹿児島県」のようにサイト名だけのサイトが実在する。
            # その場合と、見出しのほうが制度名を表している場合は h1 を採る。
            if h1 and (title in ("", name) or len(title) <= max(4, len(name))
                       or (not HIT_RE.search(title) and HIT_RE.search(h1))):
                title = h1
            outlinks = links(u, h)
            # 巡回に使うリンクを保存しておく（再実行を軽くするため）。
            # ここを削りすぎると再実行のときに制度ページへ辿り着けなくなる。
            # 旧版は 文字を16字・本数を60件 で切っていて、
            # 「事業承継・引継ぎ支援事業費補助金」のような導線からキーワードが
            # 消え、別府市は30件→4件まで落ちた（2026-12-08に実測）。
            ol = [[nu, tx[:40]] for nu, tx in outlinks
                  if in_scope(nu) or HIT_RE.search(tx)]
            # 本数で切るときは、補助金らしいリンクを先に残す
            ol.sort(key=lambda x: 0 if HIT_RE.search(x[1]) else 1)
            cache[u] = {"t": title, "l": ol[:120]}

        if title and HIT_RE.search(title) and not NG_RE.search(title):
            if h is None:
                try:
                    _, h = fetch(u, 20); fetched += 1; time.sleep(DELAY)
                except Exception:
                    h = None
            if h is not None:
                rec = extract(u, h)
                rec["title"] = clean_title(rec["title"], name)
                if (not is_hub(rec["title"]) and HIT_RE.search(rec["title"])
                        and not NG_RE.search(rec["title"])
                        # 住民・個人向けの制度は載せない（muni_filter.py を参照）。
                        # 題名が住民向けでも、本文の対象者欄が事業者なら残す。
                        and (muni_filter.is_business(rec["title"])
                             or rec.get("biz_body"))):
                    rec.update({"pref": pref, "muni": name})
                    found.append(rec)

        # 「補助金・支援」のような一覧ページに当たったら、深さ予算を戻して必ず配下へ降りる
        hub_of_interest = bool(title) and HIT_RE.search(title) and is_hub(clean_title(title, name))
        nd = 1 if hub_of_interest else d + 1
        if d < MAX_DEPTH or hub_of_interest:
            for nu, txt in outlinks:
                # 自治体サイトは一覧(/business/)と実体(/soshiki/)でパスが分かれることが多い。
                # 補助金らしいリンクテキストなら区画の外でも追いかける。
                hot = bool(HIT_RE.search(txt))
                if not (in_scope(nu) or hot): continue
                if hot and nu not in hot_seen:
                    # 補助金らしいリンクは、すでに末尾に積まれていても先頭へ繰り上げる。
                    #
                    # ⚠️ 2026-12-16 判明。範囲が "/" だと全リンクが範囲内になるので、
                    #    制度ページのURLが先に「ただのナビのリンク」として末尾に積まれ
                    #    seen に入る。あとから補助金リンクとして現れても seen で弾かれ、
                    #    先頭に入る権利を失ったまま巨大なキューの末尾で上限を迎えていた。
                    #    大牟田市はこれで /kiji00xxxx/ の記事8ページに届かず、
                    #    242ページ使って2件（修正前は43ページで6件）になっていた。
                    #    繰り上げは hot_seen で1URLにつき1回だけ。
                    hot_seen.add(nu); seen.add(nu)
                    queue.insert(0, (nu, nd))
                elif nu not in seen:
                    seen.add(nu)
                    queue.append((nu, nd))

    # 同じ制度が複数URLで拾えることがあるので、情報量の多いほうを残す
    best = {}
    for r in found:
        k = r["title"]
        score = (r["max"] > 0) + bool(r["rate"]) + bool(r["deadline"]) + bool(r["dept"])
        if k not in best or score > best[k][0]:
            best[k] = (score, r)
    found = [v[1] for v in best.values()]
    if not found and not whole_site and fetched > 0:
        # 事業者向けの区画に制度ページが無いサイトがある。範囲を広げて一度だけやり直す。
        print(f"  {name}: 区画内で0件。サイト全体で再試行します", flush=True)
        return harvest(pref, name, base, cache, force_whole=True)
    print(f"  {name}: {fetched}ページ取得 → 制度 {len(found)}件", flush=True)
    return found


def parse_args(argv):
    """--pref 県名 / --out パス / それ以外は自治体名。"""
    only, prefs, out = set(), set(), None
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("--pref", "--out") and i + 1 >= len(argv):
            sys.exit("{} には値が要ります".format(a))
        if a == "--pref":
            i += 1; prefs.add(argv[i])
        elif a == "--out":
            i += 1; out = argv[i]
        elif a.startswith("-"):
            sys.exit("知らないオプション: {}".format(a))
        else:
            only.add(a)
        i += 1
    return only, prefs, out


def main():
    only, prefs, out_path = parse_args(sys.argv[1:])
    # --out を付けると「分割実行」になる。担当した自治体の分だけを
    # そのファイルに書き、data/municipal.json には触らない。
    # CI では県ごとに8本走らせ、あとから municipal_merge.py でまとめる。
    # 282自治体を1ジョブで回すと GitHub Actions の上限6時間に収まらない。
    shard = out_path is not None
    cpath = os.path.join(ROOT, "data", "muni_cache.json")
    cache = json.load(open(cpath, encoding="utf-8")) if os.path.exists(cpath) else {}
    # リンクの持ち方を変えたら作り直す。古い形式のまま再実行すると
    # 巡回の導線が欠けて件数が静かに落ちる（上の harvest のコメント参照）。
    if cache.pop("__v", None) != CACHE_V:
        if cache:
            print("  キャッシュが古い形式なので作り直します", flush=True)
        cache = {}
    cache["__v"] = CACHE_V

    if shard:
        opath = out_path if os.path.isabs(out_path) else os.path.join(ROOT, out_path)
        d = os.path.dirname(opath)
        if d:
            os.makedirs(d, exist_ok=True)
        by_muni = {}          # 担当分だけを出す。既存データは読まない
    else:
        opath = os.path.join(ROOT, "data", "municipal.json")
        all_recs = json.load(open(opath, encoding="utf-8")) if os.path.exists(opath) else []
        by_muni = {}
        for r in all_recs:
            by_muni.setdefault(r["muni"], []).append(r)

    targets = [s for s in SITES
               if (not only or s[1] in only) and (not prefs or s[0] in prefs)]
    if not targets:
        sys.exit("対象の自治体がありません（--pref / 自治体名を見直してください）")
    workers = int(os.environ.get("MUNI_WORKERS", "4"))
    print(f"対象 {len(targets)} 自治体（{workers}並列 / 1サイトあたり{DELAY}秒間隔）", flush=True)
    import concurrent.futures as cf
    lock = threading.Lock()

    def run(site):
        pref, name, base = site
        try:
            return name, harvest(pref, name, base, cache)
        except Exception as e:
            print(f"  ! {name}: {type(e).__name__} {e}", flush=True)
            return name, []

    with cf.ThreadPoolExecutor(max_workers=workers) as ex:
        for name, recs in ex.map(run, targets):
            with lock:
                if recs: by_muni[name] = recs
                out = [r for v in by_muni.values() for r in v]
                try:
                    save_json(opath, out, indent=1)
                    # キャッシュは130MB超になる。分割実行は使い捨てのCIなので
                    # 書いても誰も読まない。8本が同時に書くと時間の無駄になる。
                    if not shard:
                        with CACHE_LOCK:
                            snapshot = dict(cache)
                        save_json(cpath, snapshot)
                except Exception as e:
                    print(f"  ! 保存に失敗: {type(e).__name__} {e}", flush=True)
    out = [r for v in by_muni.values() for r in v]
    print(f"\n合計 {len(out)}件 / {len(by_muni)}自治体 → {os.path.relpath(opath, ROOT)}")


if __name__ == "__main__":
    main()
