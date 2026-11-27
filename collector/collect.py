"""MISO & SHOYU PRICE TRACKER 수집기 — 한국·일본 대형마트 온라인몰의 미소(味噌)·쇼유(醤油) 가격을 매일 모은다.

수집 대상 (기획서 2026-11-27 기준)
  한국  SSG.COM · 롯데마트 제타 : 정상 수집
        홈플러스 : 온라인 배송 일시 중단 → 상품은 넣지 않고 재개 여부만 감시
  일본  AEON ネットスーパー · ライフネットスーパー · 西友ネットスーパー : 정상 수집

수집 방식
  마트 사이트는 자동 접속을 막거나(봇 차단) 로그인·배송지 설정이 필요해서, 기획서 주의사항대로 우회하지 않고
  공식 검색 API를 쓴다.
  한국: 네이버 쇼핑 검색 API → 판매처가 SSG·롯데마트(제타)인 상품만
  일본: 라쿠텐 시장 / 야후 쇼핑 공식 API → 판매점이 이온·라이프·세이유 계열이면 해당 몰, 그 외는 '기타 몰'

필요한 GitHub Secrets (없는 키는 그 출처만 건너뜀)
  NAVER_CLIENT_ID, NAVER_CLIENT_SECRET, RAKUTEN_APP_ID, RAKUTEN_ACCESS_KEY(새 방식일 때), YAHOO_APP_ID

결과 (docs/data/)
  latest.json   오늘 상품 전체 + 몰 상태 + 환율
  changes.json  어제와 비교: 신규 / 가격 인상·인하 / 판매 종료(사라짐) / 품절
  history.json  상품별 날짜·가격 기록 (그래프용)
  catalog.json  지금까지 본 모든 상품: 처음 본 날, 마지막 본 날, 판매 상태
  errors.json   수집 실패·경고 기록 (최근 60일)
  daily/YYYY-MM-DD.json  그날 latest 사본
"""
import json, os, re, sys, time, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

KST = timezone(timedelta(hours=9))
ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("JANG_DATA_DIR", ROOT / "docs" / "data"))
HISTORY_DAYS = 400
ERROR_DAYS = 60
UA = "miso-shoyu-tracker/3.0"

# ── 수집처 ──
MALLS = {
    "kr": [
        {"id": "ssg", "name": "SSG.COM", "group": "이마트 계열", "url": "https://www.ssg.com", "status": "active",
         "rx": r"SSG|쓱|이마트|신세계|트레이더스|emart"},
        {"id": "zetta", "name": "롯데마트 제타", "group": "롯데마트 계열", "url": "https://lottemartzetta.com", "status": "active",
         "rx": r"롯데마트|제타|ZETTA|롯데ON|롯데온|lotteon"},
        {"id": "homeplus", "name": "홈플러스", "group": "홈플러스 계열", "url": "https://www.homeplus.co.kr", "status": "paused",
         "note": "2026-11-26부터 온라인 배송 중단, 재개 시점 미정. 수집은 멈추고 재개 여부만 감시해요. (홈플러스 익스프레스는 별도 서비스라 제외)",
         "rx": r"홈플러스|homeplus"},
    ],
    "jp": [
        {"id": "aeon", "name": "AEON ネットスーパー", "group": "イオン", "url": "https://www.aeonretail.jp/netshop/", "status": "active",
         "rx": r"イオン|AEON|ｲｵﾝ"},
        {"id": "life", "name": "ライフネットスーパー", "group": "ライフ", "url": "https://www3.lifecorp.jp/netsuper/", "status": "active",
         "rx": r"ライフ(?!スタイル)|LIFE\s*NET|lifecorp"},
        {"id": "seiyu", "name": "西友ネットスーパー", "group": "西友", "url": "https://netsuper.rakuten.co.jp/seiyu/", "status": "active",
         "rx": r"西友|SEIYU|ｾｲﾕｰ|セイユー"},
    ],
}
for c in MALLS:
    for m in MALLS[c]:
        m["re"] = re.compile(m.pop("rx"), re.I)

# ── 검색 키워드 (기획서 3장) ──
KR_QUERIES = {
    "미소": ["미소", "일본 미소", "일본 된장", "된장", "백된장", "적된장", "혼합된장"],
    "쇼유": ["간장", "양조간장", "진간장", "국간장", "일본 간장", "일본식 간장", "생간장", "저염 간장"],
}
KR_MALL_PREFIX = ["SSG", "이마트", "롯데마트"]      # 마트 이름을 붙인 검색을 더해 마트 상품을 더 많이 찾음
JP_QUERIES = {
    "미소": ["味噌", "赤味噌", "白味噌", "合わせ味噌", "米味噌", "豆味噌", "麦味噌"],
    "쇼유": ["醤油", "しょうゆ", "濃口醤油", "薄口醤油", "たまり醤油", "白醤油", "生醤油", "減塩醤油"],
}
JP_MALL_PREFIX = ["イオン", "ライフ", "西友"]
JP_OTHER_LIMIT = 120               # '기타 몰'은 분류별 100g당 싼 순 상위 N개만 (파일 크기 관리)

# ── 수집 제외 (기획서: つゆ·だし·酢·ポン酢·중국산 간장·간장 베이스 소스 및 복합 조미료) ──
EXCLUDE_RULES = [
    ("츠유", r"쯔유|츠유|つゆ|ツユ|めんつゆ|麺つゆ"),
    ("다시", r"다시다|다시마|白だし|だしの素|だし醤油|だししょうゆ|ほんだし|だしパック|^(?!.*(味噌|みそ|赤だし)).*だし|다시\s*간장|다시\s*팩"),
    ("폰즈", r"폰즈|ポン酢|ぽん酢"),
    ("식초", r"식초|(?<!ポン)酢(?!豚)|ビネガー"),
    ("중국산 간장", r"중국산|中国産|이금기|李锦记|李錦記|해천|海天|노추|생추|老抽|生抽|굴소스|オイスター"),
    ("소스·복합조미료", r"소스|ソース|たれ|タレ|드레싱|ドレッシング|양념|조림|볶음|비빔|쌈장|고추장|춘장|청국장|액젓|맛간장|만능|"
                      r"즉석|된장국|된장찌개|みそ汁|味噌汁|即席|インスタント|味噌ラーメン|ラーメン|せんべい|煎餅|漬|飴|柿の種|"
                      r"선물세트|ギフト|詰め合わせ|장아찌|게장|장조림|불고기|떡볶이|라면|鍋の素|味噌煮|みそ煮|焼き|田楽"),
]
EXCLUDE_RULES = [(k, re.compile(p, re.I)) for k, p in EXCLUDE_RULES]

# ── 세부 유형 ──
MISO_TYPES = [  # (유형, 패턴) 앞에서부터 먼저 맞는 것
    ("혼합 미소", r"合わせ|あわせ|調合|혼합"),
    ("적미소", r"赤味噌|赤みそ|赤だし|赤ミソ|적된장|적미소|아카미소|八丁"),
    ("백미소", r"白味噌|白みそ|西京|白ミソ|백된장|백미소|시로미소"),
    ("보리 미소", r"麦味噌|麦みそ|麦ミソ|보리"),
    ("콩 미소", r"豆味噌|豆みそ|콩미소"),
    ("쌀 미소", r"米味噌|米みそ|米こうじ|米麹|쌀미소|쌀된장"),
]
SHOYU_TYPES = [
    ("타마리 간장", r"たまり|溜|타마리"),
    ("백간장", r"白醤油|白しょうゆ|白しょう油|시로쇼유|백간장"),
    ("연한 간장(우스구치)", r"薄口|うすくち|淡口|우스구치|연한\s*간장"),
    ("국간장", r"국간장|조선간장|집간장"),
    ("생간장", r"生醤油|生しょうゆ|生しょう油|生揚|생간장|나마쇼유"),
    ("진간장(코이구치)", r"濃口|こいくち|진간장|코이구치"),
    ("양조간장", r"양조간장|本醸造|丸大豆|양조"),
]
MISO_TYPES = [(k, re.compile(p, re.I)) for k, p in MISO_TYPES]
SHOYU_TYPES = [(k, re.compile(p, re.I)) for k, p in SHOYU_TYPES]
LOW_SALT = re.compile(r"減塩|塩分控えめ|うす塩|저염|저나트륨|덜짠|감염", re.I)

# ── 제조사·브랜드 (동일 상품 판별용 표준 이름) ──
BRANDS = [  # (표준키, 표시 이름, 원산지, 패턴)
    ("marukome", "마루코메 マルコメ", "일본", r"マルコメ|마루코메|marukome"),
    ("hikari", "히카리미소 ひかり味噌", "일본", r"ひかり味噌|히카리"),
    ("hanamaruki", "하나마루키 ハナマルキ", "일본", r"ハナマルキ|하나마루키"),
    ("takeya", "다케야 タケヤ", "일본", r"タケヤ|竹屋|다케야"),
    ("shinshuichi", "신슈이치 神州一", "일본", r"神州一|신슈이치"),
    ("miyasaka", "미야사카 みやさか", "일본", r"みやさか|宮坂|미야사카"),
    ("marusan", "마루산 マルサン", "일본", r"マルサン|마루산"),
    ("ichibiki", "이치비키 イチビキ", "일본", r"イチビキ|이치비키"),
    ("kanesa", "카네사 かねさ", "일본", r"かねさ|カネサ"),
    ("saikyo", "사이쿄미소 西京味噌", "일본", r"西京味噌|사이쿄"),
    ("kikkoman", "기꼬만 キッコーマン", "일본", r"キッコーマン|기꼬만|기코만|깃코만|kikkoman"),
    ("yamasa", "야마사 ヤマサ", "일본", r"ヤマサ|야마사|yamasa"),
    ("higeta", "히게타 ヒゲタ", "일본", r"ヒゲタ|히게타"),
    ("higashimaru", "히가시마루 ヒガシマル", "일본", r"ヒガシマル|히가시마루"),
    ("marukin", "마루킨 マルキン", "일본", r"マルキン|마루킨"),
    ("shodashima", "쇼도시마 小豆島", "일본", r"小豆島|쇼도시마"),
    ("yamaki", "야마키 ヤマキ", "일본", r"ヤマキ醸造|야마키"),
    ("fundodai", "후쇼쿠 フンドーキン", "일본", r"フンドーキン|훈도킨"),
    ("topvalu", "탑밸류 トップバリュ", "일본", r"トップバリュ|TOPVALU|탑밸류"),
    ("minnaok", "みなさまのお墨付き(西友)", "일본", r"お墨付き"),
    ("sempio", "샘표", "한국", r"샘표|sempio"),
    ("mongo", "몽고", "한국", r"몽고간장|몽고식품|몽고\s"),
    ("chungjungone", "청정원(대상)", "한국", r"청정원|대상\s|순창"),
    ("haechandle", "해찬들(CJ)", "한국", r"해찬들"),
    ("cj", "CJ 백설", "한국", r"CJ|백설|씨제이"),
    ("ottogi", "오뚜기", "한국", r"오뚜기"),
    ("sajo", "사조", "한국", r"사조"),
    ("shinsongsikpum", "신송", "한국", r"신송"),
    ("nobrand", "노브랜드(이마트)", "한국", r"노브랜드|no\s*brand"),
    ("peacock", "피코크(이마트)", "한국", r"피코크|peacock"),
    ("ohmyeongjang", "요리하다(롯데)", "한국", r"요리하다"),
]
BRANDS = [(k, n, o, re.compile(p, re.I)) for k, n, o, p in BRANDS]

PROMO_RE = re.compile(r"(\d\+\d|1\+1|2\+1|쿠폰|특가|할인|행사|타임딜|기획|증정|덤|"
                      r"ポイント\s*\d+\s*倍|P\s*\d+\s*倍|セール|特価|割引|クーポン|まとめ買い|お買い得|SALE)", re.I)

def http_json(url, headers=None, tries=3):
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, **(headers or {})})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 500, 502, 503) and i < tries - 1:
                time.sleep(2 + i * 3); continue
            body = e.read()[:300].decode("utf-8", "replace")
            raise RuntimeError(f"HTTP {e.code} {body}")
        except Exception as e:
            last = e
            if i < tries - 1: time.sleep(2); continue
            raise
    raise RuntimeError(str(last))

def clean(s):
    s = re.sub(r"<[^>]+>", "", s or "")
    for a, b in (("&amp;", "&"), ("&quot;", '"'), ("&#39;", "'"), ("&lt;", "<"), ("&gt;", ">")):
        s = s.replace(a, b)
    return re.sub(r"\s+", " ", s).strip()

def category(name, hint):
    if re.search(r"간장|醤油|しょうゆ|しょう油|ショウユ|soy\s*sauce", name, re.I): return "쇼유"
    if re.search(r"된장|미소|味噌|みそ|ミソ|miso", name, re.I): return "미소"
    return hint

def subtype(name, cat, country):
    for k, rx in (MISO_TYPES if cat == "미소" else SHOYU_TYPES):
        if rx.search(name): return k
    if cat == "미소" and country == "kr" and not re.search(r"미소|일본|味噌", name): return "한식 된장"
    if cat == "쇼유" and country == "jp": return "진간장(코이구치)" if re.search(r"醤油|しょうゆ", name) else "기타"
    return "유형 미표기"

SIZE_RE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(kg|KG|㎏|ｋｇ|g|G|ｇ|グラム|ml|mL|ML|㎖|ｍｌ|L|l|ℓ|Ｌ|리터|リットル)(?![a-zA-Z])")
COUNT_RE = re.compile(r"(?:[x×Xｘ*]\s*(\d+)\s*(?:개|병|本|個|袋|入|팩|P)?|(\d+)\s*(?:개입|병입|本入り|本セット|個入り|個セット|袋入り|入り|본|개|병|팩|本|個))")

def size_info(name):
    """용량 문자열, 총량(g 또는 ml), 단위, 개수"""
    m = SIZE_RE.search(name)
    if not m: return "", None, None, 1
    v = float(m.group(1).replace(",", ".")); u = m.group(2).lower()
    if u in ("kg", "㎏", "ｋｇ"): base, unit = v * 1000, "g"
    elif u in ("g", "ｇ", "グラム"): base, unit = v, "g"
    elif u in ("l", "ℓ", "ｌ", "리터", "リットル"): base, unit = v * 1000, "ml"
    else: base, unit = v, "ml"
    cnt = 1
    c = COUNT_RE.search(name[m.end():m.end() + 14])
    if c:
        n = int(c.group(1) or c.group(2))
        if 1 < n <= 48: cnt = n
    label = f"{m.group(1)}{m.group(2)}" + (f"×{cnt}" if cnt > 1 else "")
    return label, base * cnt, unit, cnt

def brand_of(name, maker=""):
    text = f"{maker} {name}"
    for k, n, o, rx in BRANDS:
        if rx.search(text): return k, n, o
    return None, (maker or "").strip(), None

def origin_of(name, country, brand_origin):
    if re.search(r"일본산|일본\s*수입|日本製|国産|国内産|일본직수입", name): return "일본"
    if re.search(r"중국산|中国産", name): return "기타"
    if re.search(r"국내산|국산|한국산", name) and country == "kr": return "한국"
    if brand_origin: return brand_origin
    return "일본" if country == "jp" else "한국"

def excluded(name):
    for k, rx in EXCLUDE_RULES:
        if rx.search(name): return k
    return None

def promo_of(name):
    found = []
    for m in PROMO_RE.finditer(name):
        t = m.group(0)
        if t not in found: found.append(t)
    return " · ".join(found[:3])

def finish(it, hint):
    """공통 항목 계산: 분류, 세부 유형, 브랜드, 원산지, 용량, 단위가격, 할인율, 동일 상품 키"""
    name = it["name"]
    it["category"] = category(name, hint)
    if not it.get("price"): return None
    it["subtype"] = subtype(name, it["category"], it["country"])
    it["low_salt"] = bool(LOW_SALT.search(name))
    bkey, bname, borigin = brand_of(name, it.get("maker", ""))
    it["brand_key"] = bkey
    if bkey: it["brand"] = bname
    it["origin"] = origin_of(name, it["country"], borigin)
    label, total, unit, cnt = size_info(name)
    it["size"], it["size_total"], it["unit"], it["pack"] = label, total, unit, cnt
    if total and total >= 50:
        it["unit_price"] = round(it["price"] / total * 100, 1)
    reg = it.get("regular_price")
    if reg and reg > it["price"]:
        it["discount_rate"] = round((reg - it["price"]) / reg * 100, 1)
    else:
        it["regular_price"] = reg if reg and reg >= it["price"] else None
    promo = promo_of(name)
    if it.get("promo"): promo = " · ".join(x for x in (it["promo"], promo) if x)
    it["promo"] = promo or None
    ex = excluded(name)
    if ex: it["excluded"] = ex
    # 동일 상품 판별: 바코드(JAN) 우선, 없으면 브랜드+분류+저염 여부+1개 용량
    # (세부 유형은 한국어·일본어 표기 차이로 어긋나기 쉬워 키에서 빼고 화면에 따로 보여 줌)
    if it.get("jan"):
        it["match_key"] = "jan:" + it["jan"]
    if bkey and total:
        one = round(total / cnt)
        it["group_key"] = f"{bkey}|{it['category']}|{'저염' if it['low_salt'] else ''}|{one}{unit}"
    return it

def mall_of(country, seller):
    for m in MALLS[country]:
        if m["re"].search(seller or ""): return m["id"]
    return "other"

def hint_of(q):
    return "쇼유" if re.search(r"간장|醤油|しょうゆ", q) else "미소"

# ── 한국: 네이버 쇼핑 ──
def naver(errors, now_iso):
    cid, sec = os.environ.get("NAVER_CLIENT_ID"), os.environ.get("NAVER_CLIENT_SECRET")
    if not (cid and sec):
        errors.append(("kr", "NAVER_CLIENT_ID / NAVER_CLIENT_SECRET 이 없어 한국 수집을 건너뜀")); return [], 0, 0
    base_q = [q for qs in KR_QUERIES.values() for q in qs]
    queries = [(q, 5) for q in base_q] + [(f"{p} {q}", 2) for q in base_q for p in KR_MALL_PREFIX]
    out, calls, homeplus_seen = {}, 0, 0
    for q, pages in queries:
        for page in range(pages):
            url = "https://openapi.naver.com/v1/search/shop.json?" + urllib.parse.urlencode(
                {"query": q, "display": 100, "start": 1 + page * 100, "sort": "sim", "exclude": "used:rental"})
            try:
                res = http_json(url, {"X-Naver-Client-Id": cid, "X-Naver-Client-Secret": sec}); calls += 1
            except Exception as e:
                errors.append(("kr", f"네이버 '{q}' {page + 1}쪽: {e}")); break
            rows = res.get("items", [])
            for r in rows:
                seller = r.get("mallName") or ""
                mid = mall_of("kr", seller)
                if mid == "homeplus":                      # 일시 중단 몰: 상품은 빼고 '보였다'는 신호만 기록
                    if not re.search(r"익스프레스|express", seller, re.I): homeplus_seen += 1
                    continue
                if mid == "other": continue
                pid = "nv:" + str(r.get("productId"))
                if pid in out: continue
                lp = r.get("lprice"); hp = r.get("hprice")
                it = finish({"id": pid, "country": "kr", "mall": mid, "seller": seller, "name": clean(r.get("title")),
                             "maker": r.get("maker") or "", "brand": r.get("brand") or r.get("maker") or "",
                             "price": int(lp) if str(lp or "").isdigit() else None,
                             "regular_price": None,                 # 네이버 API는 할인 전 가격을 주지 않음
                             "image": r.get("image"), "url": r.get("link"),
                             "status": "판매중", "collected_at": now_iso, "source": "naver"}, hint_of(q))
                if it: out[pid] = it
            if len(rows) < 100: break
            time.sleep(0.12)
        print(f"[KR] {q}: 누적 {len(out)}", flush=True)
    return list(out.values()), calls, homeplus_seen

# ── 일본: 라쿠텐 ──
def rakuten(errors, now_iso):
    app, key = os.environ.get("RAKUTEN_APP_ID"), os.environ.get("RAKUTEN_ACCESS_KEY")
    if not app:
        errors.append(("jp", "RAKUTEN_APP_ID 가 없어 라쿠텐을 건너뜀")); return [], 0
    ref = os.environ.get("RAKUTEN_REFERER") or os.environ.get("PAGES_URL") or ""
    endpoints = []
    if key: endpoints.append(("https://openapi.rakuten.co.jp/ichibams/api/IchibaItem/Search/20220601", {"accessKey": key}))
    endpoints.append(("https://app.rakuten.co.jp/services/api/IchibaItem/Search/20220601", {}))
    base_q = [q for qs in JP_QUERIES.values() for q in qs]
    queries = [(q, 4) for q in base_q] + [(f"{p} {c}", 3) for c in ("味噌", "醤油") for p in JP_MALL_PREFIX]
    out, calls, ep, last = {}, 0, None, None
    for q, pages in queries:
        for page in range(1, pages + 1):
            params = {"applicationId": app, "keyword": q, "hits": 30, "page": page, "format": "json",
                      "formatVersion": 2, "availability": 0, "sort": "standard"}
            res = None
            for base, extra in ([ep] if ep else endpoints):
                try:
                    res = http_json(base + "?" + urllib.parse.urlencode({**params, **extra}),
                                    {"Referer": ref, "Origin": ref.rstrip("/")} if ref else None)
                    ep = (base, extra); calls += 1; break
                except Exception as e:
                    last = e
            if res is None:
                errors.append(("jp", f"라쿠텐 '{q}': {last}")); break
            for r in res.get("Items") or res.get("items") or []:
                r = r.get("Item", r)
                iid = "rk:" + str(r.get("itemCode"))
                if iid in out: continue
                imgs = r.get("mediumImageUrls") or []
                img = imgs[0] if imgs else None
                if isinstance(img, dict): img = img.get("imageUrl")
                shop = r.get("shopName") or ""
                it = finish({"id": iid, "country": "jp", "mall": mall_of("jp", shop), "seller": shop,
                             "name": clean(r.get("itemName")), "maker": "", "brand": "",
                             "price": r.get("itemPrice"), "regular_price": None,
                             "promo": ("ポイント" + str(r.get("pointRate")) + "倍") if (r.get("pointRate") or 1) > 1 else None,
                             "promo_start": r.get("pointRateStartTime") or None, "promo_end": r.get("pointRateEndTime") or None,
                             "image": img, "url": r.get("itemUrl"),
                             "status": "판매중" if r.get("availability", 1) == 1 else "품절",
                             "collected_at": now_iso, "source": "rakuten"}, hint_of(q))
                if it: out[iid] = it
            if page >= (res.get("pageCount") or 1): break
            time.sleep(1.1)
        print(f"[JP 楽天] {q}: 누적 {len(out)}", flush=True)
    return list(out.values()), calls

# ── 일본: 야후 쇼핑 ──
def ts_date(v):
    try: return datetime.fromtimestamp(int(v), KST).strftime("%Y-%m-%d")
    except Exception: return None

def yahoo(errors, now_iso):
    app = os.environ.get("YAHOO_APP_ID")
    if not app:
        errors.append(("jp", "YAHOO_APP_ID 가 없어 야후 쇼핑을 건너뜀")); return [], 0
    base_q = [q for qs in JP_QUERIES.values() for q in qs]
    queries = [(q, 3) for q in base_q] + [(f"{p} {c}", 2) for c in ("味噌", "醤油") for p in JP_MALL_PREFIX]
    out, calls = {}, 0
    for q, pages in queries:
        for k in range(pages):
            url = "https://shopping.yahooapis.jp/ShoppingWebService/V3/itemSearch?" + urllib.parse.urlencode(
                {"appid": app, "query": q, "results": 50, "start": 1 + k * 50, "condition": "new"})
            try:
                res = http_json(url); calls += 1
            except Exception as e:
                errors.append(("jp", f"야후 '{q}': {e}")); break
            hits = res.get("hits", [])
            for r in hits:
                iid = "yh:" + str(r.get("code"))
                if iid in out: continue
                seller = (r.get("seller") or {}).get("name") or ""
                pl = r.get("priceLabel") or {}
                regular = pl.get("fixedPrice") or pl.get("defaultPrice")
                sale = pl.get("discountedPrice") or r.get("price")
                brand = (r.get("brand") or {}).get("name") or ""
                it = finish({"id": iid, "country": "jp", "mall": mall_of("jp", seller), "seller": seller,
                             "name": clean(r.get("name")), "maker": brand, "brand": brand,
                             "price": sale, "regular_price": regular,
                             "promo_start": ts_date(pl.get("periodStart")), "promo_end": ts_date(pl.get("periodEnd")),
                             "jan": (r.get("janCode") or "") or None,
                             "image": (r.get("image") or {}).get("medium"), "url": r.get("url"),
                             "status": "판매중" if r.get("inStock", True) else "품절",
                             "collected_at": now_iso, "source": "yahoo"}, hint_of(q))
                if it: out[iid] = it
            if len(hits) < 50: break
            time.sleep(1.1)
        print(f"[JP Yahoo] {q}: 누적 {len(out)}", flush=True)
    return list(out.values()), calls

def trim_other(items):
    keep = [i for i in items if i["mall"] != "other"]
    other = sorted((i for i in items if i["mall"] == "other" and not i.get("excluded") and i.get("status") == "판매중"),
                   key=lambda i: (i.get("unit_price") or 1e9, i["price"]))
    per = {}
    for i in other:
        k = i["category"]
        if per.get(k, 0) < JP_OTHER_LIMIT:
            keep.append(i); per[k] = per.get(k, 0) + 1
    return keep

def jpy_rate(prev, errors):
    try:
        r = http_json("https://open.er-api.com/v6/latest/JPY")
        v = r["rates"]["KRW"]
        if 3 < v < 30: return round(v, 3)
    except Exception as e:
        errors.append(("all", f"환율: {e} → 이전 환율 사용"))
    return prev or 9.3

def diff(prev, cur):
    p = {i["id"]: i for i in prev}; c = {i["id"]: i for i in cur}
    ch = {"new": [i for i in c if i not in p], "price_up": [], "price_down": [], "sold_out": [], "back_in_stock": [],
          "removed": [{"id": i, "name": p[i]["name"], "mall": p[i].get("mall"), "country": p[i].get("country"),
                       "price": p[i].get("price")} for i in p if i not in c and not p[i].get("excluded")]}
    ch["new"] = [i for i in ch["new"] if not c[i].get("excluded")]
    for i, it in c.items():
        o = p.get(i)
        if not o or it.get("excluded"): continue
        if o.get("price") and it["price"] != o["price"]:
            ch["price_up" if it["price"] > o["price"] else "price_down"].append(
                {"id": i, "from": o["price"], "to": it["price"], "pct": round((it["price"] - o["price"]) / o["price"] * 100, 1)})
        if it.get("status") == "품절" and o.get("status") != "품절": ch["sold_out"].append(i)
        if it.get("status") == "판매중" and o.get("status") == "품절": ch["back_in_stock"].append(i)
    return ch

def load(p, d):
    try: return json.loads(p.read_text(encoding="utf-8"))
    except Exception: return d

def mall_status(kr_items, jp_items, homeplus_seen, prev):
    out = []
    for c, items in (("kr", kr_items), ("jp", jp_items)):
        for m in MALLS[c]:
            row = {k: v for k, v in m.items() if k != "re"}
            row["country"] = c
            row["count"] = sum(1 for i in items if i["mall"] == m["id"] and not i.get("excluded"))
            if m["id"] == "homeplus":
                row["seen_today"] = homeplus_seen
                prev_hp = next((x for x in prev.get("malls", []) if x.get("id") == "homeplus"), {})
                streak = (prev_hp.get("seen_days", 0) + 1) if homeplus_seen else 0
                row["seen_days"] = streak
                row["resume_signal"] = streak >= 3      # 3일 연속 홈플러스 상품이 보이면 '재개 가능성' 표시
            out.append(row)
    if jp_items:
        out.append({"id": "other", "name": "기타 몰", "country": "jp", "status": "reference",
                    "note": "6개 마트 외 라쿠텐·야후 판매점 (참고용, 100g당 싼 순 일부만)",
                    "count": sum(1 for i in jp_items if i["mall"] == "other" and not i.get("excluded"))})
    return out

def main():
    now = datetime.now(KST); today = now.strftime("%Y-%m-%d"); now_iso = now.isoformat(timespec="seconds")
    DATA.mkdir(parents=True, exist_ok=True)
    prev = load(DATA / "latest.json", {})
    errors = []
    kr, n1, hp_seen = naver(errors, now_iso)
    rk, n2 = rakuten(errors, now_iso)
    yh, n3 = yahoo(errors, now_iso)
    jp = trim_other(rk + yh)
    prev_items = prev.get("items", [])
    if not kr and prev_items:
        kr = [i for i in prev_items if i.get("country") == "kr"]; errors.append(("kr", "한국 수집 0건 → 이전 자료 유지"))
    if not jp and prev_items:
        jp = [i for i in prev_items if i.get("country") == "jp"]; errors.append(("jp", "일본 수집 0건 → 이전 자료 유지"))
    items = sorted(kr + jp, key=lambda i: (i["country"], i["category"], i["mall"], i["price"]))
    # 오류 기록 저장 (실패해도 남김)
    elog = load(DATA / "errors.json", [])
    cutoff_e = (now - timedelta(days=ERROR_DAYS)).strftime("%Y-%m-%d")
    elog = [e for e in elog if e.get("date", "") >= cutoff_e and e.get("date") != today]
    elog += [{"date": today, "at": now_iso, "scope": s, "message": m} for s, m in errors]
    dump = lambda p, o, **kw: p.write_text(json.dumps(o, ensure_ascii=False, **kw), encoding="utf-8")
    dump(DATA / "errors.json", elog, indent=1)
    if not items:
        print("\n".join(m for _, m in errors)); sys.exit(1)
    latest = {"version": 3, "date": today, "generated_at": now_iso,
              "jpy_krw": jpy_rate(prev.get("jpy_krw"), errors), "api_calls": n1 + n2 + n3,
              "malls": mall_status(kr, jp, hp_seen, prev),
              "errors": [m for _, m in errors], "items": items}
    changes = {"date": today, "since": prev.get("date"), **diff(prev_items, items)}
    (DATA / "daily").mkdir(exist_ok=True)
    dump(DATA / "latest.json", latest, separators=(",", ":"))
    dump(DATA / "daily" / f"{today}.json", latest, separators=(",", ":"))
    dump(DATA / "changes.json", changes, indent=1)
    # 가격 기록: [날짜, 판매가, 정상가]
    hist = load(DATA / "history.json", {})
    cutoff = (now - timedelta(days=HISTORY_DAYS)).strftime("%Y-%m-%d")
    for it in items:
        h = [x for x in hist.get(it["id"], []) if x[0] != today and x[0] >= cutoff]
        h.append([today, it["price"], it.get("regular_price")]); hist[it["id"]] = h
    hist = {k: v for k, v in hist.items() if v and v[-1][0] >= cutoff}
    dump(DATA / "history.json", hist, separators=(",", ":"))
    # 상품 대장: 신규 자동 등록, 품절·판매 종료 표시
    cat = load(DATA / "catalog.json", {})
    seen = set()
    for it in items:
        seen.add(it["id"])
        row = cat.get(it["id"]) or {"first_seen": today}
        row.update({"name": it["name"], "country": it["country"], "mall": it["mall"], "last_seen": today,
                    "last_price": it["price"], "status": it.get("status", "판매중")})
        cat[it["id"]] = row
    for k, row in cat.items():
        if k not in seen and row.get("status") != "판매 종료":
            gone = (now.date() - datetime.strptime(row["last_seen"], "%Y-%m-%d").date()).days
            row["status"] = "판매 종료" if gone >= 7 else "미확인"   # 7일 넘게 안 보이면 판매 종료로 봄
    dump(DATA / "catalog.json", cat, separators=(",", ":"))
    print(f"완료 {today}: 한국 {len(kr)} / 일본 {len(jp)} / API {n1 + n2 + n3}회 / 경고 {len(errors)} / 홈플러스 신호 {hp_seen}")
    for _, m in errors: print(" -", m)

if __name__ == "__main__":
    main()
