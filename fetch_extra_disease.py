"""농식품부 보도자료 RSS + WADIS(야생 ASF·AI) → disease_status.json 의 recent 보강.

- KAHIS(fetch_kahis.py)가 채운 recent 를 기준으로:
  1) 농식품부 보도자료 RSS(키 불필요)에서 최근 30일 가축질병 확진·발생·H5 항원 확인 건을 추출해
     KAHIS 에 아직 없는 건만 src="농식품부 속보" 로 추가한다.
  2) WADIS 공개 공간정보(키 불필요)에서 최근 30일 야생멧돼지 ASF 양성, 야생조류 고병원성 AI 건을 추출해
     src="WADIS" 로 추가한다(리·번지·좌표·시료번호는 읽자마자 버리고 시도·시군·읍면동만 남긴다).
- 각 소스가 일시적으로 응답하지 않아도 경고만 남기고 나머지 소스·기존 KAHIS 데이터는 유지한다.

사용: python3 fetch_extra_disease.py [--dry]   (--dry: 파일을 쓰지 않고 요약만 출력)
"""
import datetime
import html
import json
import logging
import os
import re
import sys
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import OrderedDict
from pathlib import Path
from zoneinfo import ZoneInfo

BASE = Path(__file__).parent
DISEASE = BASE / "disease_status.json"
GEO = BASE / "map_geo.json"
MAFRA_RSS_URL = "https://www.mafra.go.kr/bbs/home/792/rssList.do?row=200"
WADIS_URL = "https://wadis.go.kr/gis/searchPublicList.do"
SAFEKOREA_URL = "https://www.safekorea.go.kr/safekorea-kor/ctim/cmsg/calamitySms.do"
DAYS = 30
DEDUP_DAYS = 7
UA = "Mozilla/5.0"
log = logging.getLogger("extra_disease")

SIDO = {
    "서울특별시": "서울", "서울시": "서울", "서울": "서울",
    "부산광역시": "부산", "부산시": "부산", "부산": "부산",
    "대구광역시": "대구", "대구시": "대구", "대구": "대구",
    "인천광역시": "인천", "인천시": "인천", "인천": "인천",
    "대전광역시": "대전", "대전시": "대전", "대전": "대전",
    "울산광역시": "울산", "울산시": "울산", "울산": "울산",
    "세종특별자치시": "세종", "세종시": "세종", "세종": "세종",
    "경기도": "경기", "경기": "경기",
    "강원특별자치도": "강원", "강원도": "강원", "강원": "강원",
    "충청북도": "충북", "충북": "충북",
    "충청남도": "충남", "충남": "충남",
    "전북특별자치도": "전북", "전라북도": "전북", "전북": "전북",
    "전라남도": "전남광주", "전남": "전남광주", "광주광역시": "전남광주", "광주시": "전남광주",
    "광주": "전남광주", "전남광주통합특별시": "전남광주", "전남광주": "전남광주",
    "경상북도": "경북", "경북": "경북",
    "경상남도": "경남", "경남": "경남",
    "제주특별자치도": "제주", "제주도": "제주", "제주": "제주",
}

EXTRA_SOURCES = [
    {"name": "농식품부 보도자료", "url": "https://www.mafra.go.kr/bbs/home/792/artclList.do"},
    {"name": "국민안전24 재난문자", "url": "https://www.safekorea.go.kr/safekorea-kor/ctim/cmsg/calamitySms.do?menuSn=34&firstYn=Y"},
    {"name": "WADIS 야생동물질병관리시스템", "url": "https://wadis.go.kr/gis/public.do"},
]


def load_known_sigungu():
    """map_geo.json 에서 시도별 시군 약칭 집합을 만든다 (보도자료 제목에서 시군명 오탐 방지)."""
    by_sido = {}
    geo = json.loads(GEO.read_text(encoding="utf-8"))
    for f in geo["feats"]:
        sido = SIDO.get(f["sidoFull"], f.get("sido"))
        if not sido:
            continue
        name = f["name"]
        # '수원시장안구' 같은 구 있는 시는 시 단위('수원시', '수원')도 함께 등록
        m = re.match(r"^(\S+시)\S+구$", name)
        base = m.group(1) if m else name.split()[0]
        short = re.sub(r"[시군구]$", "", base) if len(base) > 2 else base
        by_sido.setdefault(sido, set()).update({name, base, short})
    return by_sido


def dis_norm(dis):
    if "구제역" in dis:
        return "fmd"
    if "아프리카" in dis or "ASF" in dis:
        return "asf"
    if "럼피스킨" in dis:
        return "lsd"
    if "항원" in dis:
        return "ai_h5"
    if "조류" in dis or "AI" in dis:
        return "ai"
    return dis


def place_from_addr(addr):
    """주소 문자열 → (시도 약칭, 시군 약칭, '시군 읍면동' 또는 None). 리·번지는 버린다."""
    t = addr.split()
    if not t or t[0] not in SIDO:
        return None
    sido = SIDO[t[0]]
    if len(t) < 2:
        return sido, sido, None
    if sido == "세종":
        emd = next((x for x in t[1:] if re.fullmatch(r"\S+[읍면동]", x) and not x.endswith("리")), None)
        return sido, "세종", (f"세종시 {emd}" if emd else None)
    sg = next((x for x in t[1:] if re.fullmatch(r"\S+[시군]", x)), None)
    if sg is None:
        sg = t[1]
    sg_idx = t.index(sg)
    # '수원시 장안구 천천동' 처럼 구가 붙은 시는 map_geo.json 형식('수원시장안구 천천동')에 맞춘다
    emd_sg = sg
    next_idx = sg_idx + 1
    if sg.endswith("시") and next_idx < len(t) and re.fullmatch(r"\S+구", t[next_idx]):
        emd_sg = sg + t[next_idx]
        next_idx += 1
    emd = next((x for x in t[next_idx:] if re.fullmatch(r"\S+[읍면동]", x) and not x.endswith("리")), None)
    sg_short = re.sub(r"[시군구]$", "", sg) if len(sg) > 2 else sg
    emd_str = None
    if emd and re.fullmatch(r"\S+[시군구]", emd_sg):
        emd_str = f"{emd_sg} {emd}"
    return sido, sg_short, emd_str


def http_fetch(url, data=None, headers=None, retries=3):
    hdr = {"User-Agent": UA}
    if headers:
        hdr.update(headers)
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, data=data, headers=hdr)
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.read().decode("utf-8", "replace")
        except Exception as e:
            log.warning("요청 실패(%s) %d/%d", type(e).__name__, attempt + 1, retries)
            time.sleep(2 * (attempt + 1))
    raise RuntimeError("요청 3회 실패")


# ---------- 1. 농식품부 보도자료 RSS ----------

EXCLUDE_TITLE = ("현장 점검", "방역실태", "점검회의", "간담회", "전문가", "위험주의보", "총력 대응", "설명회", "수출", "대책회의")
CONFIRM_PAT = re.compile(r"확진|발생|추가\s*확인|확인되어|항원\s*확인|검출")


def classify_mafra_disease(title):
    if "구제역" in title:
        return "구제역"
    if "아프리카돼지열병" in title or re.search(r"\bASF\b", title):
        return "아프리카돼지열병"
    if "럼피스킨" in title:
        return "럼피스킨"
    if "H5" in title and ("항원" in title or "조류인플루엔자" in title) and "고병원성" not in title:
        return "H5형 AI 항원 확인"
    if "고병원성" in title and ("조류인플루엔자" in title or re.search(r"\bAI\b", title)):
        return "고병원성 AI"
    return None


def extract_species(title):
    for pat, label in (
        (r"산란계", "산란계"), (r"육용오리", "육용오리"), (r"종오리", "종오리"),
        (r"육계", "육계"), (r"종계", "종계"), (r"토종닭", "토종닭"),
        (r"메추리", "메추리"), (r"오리", "오리"), (r"가금", "가금"),
        (r"한우", "한우"), (r"젖소", "젖소"), (r"육우", "육우"),
        (r"소\(牛\)|소\s*농장", "소"),
        (r"돼지|양돈", "돼지"),
        (r"야생멧돼지", "야생멧돼지"), (r"야생조류", "야생조류"),
        (r"야생포유류", "야생포유류"), (r"조류학습장", "조류"),
    ):
        if re.search(pat, title):
            return label
    return "가축"


def extract_places_from_title(title, known_sg):
    """제목에서 (시도 약칭, 시군 약칭) 쌍을 모두 추출한다."""
    sido_keys = sorted(SIDO.keys(), key=len, reverse=True)
    pat = re.compile(r"(?<![가-힣])(" + "|".join(re.escape(k) for k in sido_keys) + r")\s+([가-힣]{2,6})")
    found = []
    for m in pat.finditer(title):
        sido = SIDO[m.group(1)]
        cand = m.group(2)
        short = re.sub(r"[시군구]$", "", cand) if len(cand) > 2 else cand
        valid = known_sg.get(sido, set())
        if cand in valid or short in valid:
            pair = (sido, short)
            if pair not in found:
                found.append(pair)
    return found


def fetch_mafra_rss(frm, known_sg):
    """농식품부 보도자료 RSS에서 최근 30일 가축질병 발생/확진/항원 확인 건을 뽑는다."""
    raw = http_fetch(MAFRA_RSS_URL)
    root = ET.fromstring(raw)
    rows = []
    for it in root.findall(".//item"):
        title = re.sub(r"\s+", " ", (it.findtext("title") or "")).strip()
        pub = (it.findtext("pubDate") or "").strip()[:10]
        if not re.fullmatch(r"\d{4}-\d\d-\d\d", pub) or pub < frm:
            continue
        if any(ex in title for ex in EXCLUDE_TITLE):
            continue
        if not CONFIRM_PAT.search(title):
            continue
        dis = classify_mafra_disease(title)
        if not dis:
            continue
        places = extract_places_from_title(title, known_sg)
        if not places:
            log.info("보도자료 지역 미추출 건너뜀: %s | %s", pub, title)
            continue
        sp = extract_species(title)
        for sido, sg in places:
            rows.append((pub, dis, sp, sido, sg, None, "농식품부 속보"))
    log.info("농식품부 RSS: %d건 추출", len(rows))
    return rows


# ---------- 2. WADIS (야생 ASF · 야생 고병원성 AI) ----------

def parse_html_table(s):
    rows = []
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", s, re.S):
        tds = [re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", x))).strip()
               for x in re.findall(r"<td[^>]*>(.*?)</td>", tr, re.S)]
        if tds:
            rows.append(tds)
    return rows


def norm_wadis_date(s):
    s = s.strip()
    if re.fullmatch(r"\d{4}-\d\d-\d\d", s):
        return s
    m = re.fullmatch(r"(\d{2})/(\d{2})/(\d{2})", s)
    if m:
        return f"20{m.group(1)}-{m.group(2)}-{m.group(3)}"
    return None


def fetch_wadis(frm, to):
    """WADIS 공개 공간정보에서 야생 ASF 양성 및 야생조류 고병원성 AI 건을 뽑는다."""
    rows = []

    # (1) 야생 ASF
    payload_asf = json.dumps({
        "virusType": "ASF", "startDate": frm, "endDate": to,
        "sdStat": "", "sggStat": "", "spcsSeq": "N",
    }).encode("utf-8")
    asf_html = http_fetch(WADIS_URL, data=payload_asf, headers={"Content-Type": "application/json"})
    asf_cnt = 0
    for c in parse_html_table(asf_html):
        # ['시료번호', '양성번호', '주소', '시도', '시군구', '읍면동', '포획유형', '포획일', '결과', '위도', '경도', '확진일', ...]
        if len(c) < 12 or "양성" not in c[8]:
            continue
        d = norm_wadis_date(c[11]) or norm_wadis_date(c[7])
        if not d or d < frm:
            continue
        p = place_from_addr(f"{c[3]} {c[4]} {c[5]}")
        if not p:
            continue
        sido, sg, emd = p
        rows.append((d, "아프리카돼지열병", "야생멧돼지", sido, sg, emd, "WADIS"))
        asf_cnt += 1

    # (2) 야생 AI (고병원성만)
    time.sleep(0.5)
    payload_ai = json.dumps({
        "virusType": "AI", "startDate": frm, "endDate": to,
        "sdStat": "", "sggStat": "", "spcsSeq": "N",
    }).encode("utf-8")
    ai_html = http_fetch(WADIS_URL, data=payload_ai, headers={"Content-Type": "application/json"})
    ai_cnt = 0
    for c in parse_html_table(ai_html):
        # ['시료번호', '채취일', '조류 종', '시료종류', '주소', '상세주소', 'Realtime-PCR', '유전형 결과', '병원성 결과', '위도', '경도']
        if len(c) < 9 or "고병원성" not in c[8]:
            continue
        d = norm_wadis_date(c[1])
        if not d or d < frm:
            continue
        p = place_from_addr(c[4])
        if not p:
            continue
        sido, sg, emd = p
        rows.append((d, "고병원성 AI", "야생조류", sido, sg, emd, "WADIS"))
        ai_cnt += 1

    log.info("WADIS: 야생 ASF %d건, 야생 고병원성 AI %d건", asf_cnt, ai_cnt)
    return rows


# ---------- 3. 국민안전24 (행안부 긴급재난문자, 키 불필요) ----------

SMS_EXCLUDE = ("훈련", "모의", "가상", "해제", "종식")
SMS_CONFIRM = re.compile(r"발생|확진|검출|항원|양성")


def classify_sms_disease(msg):
    if "구제역" in msg:
        return "구제역"
    if "아프리카돼지열병" in msg or "돼지열병" in msg or re.search(r"\bASF\b", msg):
        return "아프리카돼지열병"
    if "럼피스킨" in msg:
        return "럼피스킨"
    if "H5" in msg and "항원" in msg and "고병원성" not in msg:
        return "H5형 AI 항원 확인"
    if "조류인플루엔자" in msg or re.search(r"(고병원성\s*)?AI\s*(발생|확진|검출|항원|양성)", msg):
        return "고병원성 AI"
    return None


def fetch_safekorea_sms(frm, to, known_sg):
    """국민안전24 공개 재난문자 목록에서 최근 30일 가축질병 발생 속보를 추출한다."""
    queries = [
        {"cOcrcType": "DST200", "dsstrSeId": "41"},   # 가축질병
        {"cOcrcType": "DST200", "dsstrSeId": "37"},   # AI
        {"keyword": "구제역"},
        {"keyword": "돼지열병"},
        {"keyword": "럼피스킨"},
    ]
    seen = set()
    rows = []
    for q in queries:
        params = {"menuSn": "34", "startDate": frm, "endDate": to, "currentPage": "1", "readYn": "Y"}
        params.update(q)
        body = urllib.parse.urlencode(params).encode("utf-8")
        page = http_fetch(SAFEKOREA_URL, data=body, headers={"Content-Type": "application/x-www-form-urlencoded"})
        for c in parse_html_table(page):
            if len(c) < 2 or "데이터가 존재하지 않습니다" in c[0]:
                continue
            txt = c[1]
            m_dt = re.search(r"발송일시\s*:\s*(\d{4})/(\d{2})/(\d{2})", txt)
            if not m_dt:
                continue
            d = f"{m_dt.group(1)}-{m_dt.group(2)}-{m_dt.group(3)}"
            if d < frm:
                continue
            msg = txt.split("ㆍ 발송일시")[0].strip()
            sig = (d, msg[:50])
            if sig in seen:
                continue
            seen.add(sig)
            if any(ex in msg for ex in SMS_EXCLUDE) or not SMS_CONFIRM.search(msg):
                continue
            dis = classify_sms_disease(msg)
            if not dis:
                continue
            m_area = re.search(r"송출지역\s*:\s*(.+)$", txt)
            places = []
            if m_area:
                for chunk in m_area.group(1).split(","):
                    p = place_from_addr(chunk.strip())
                    if p and p[0] != p[1]:
                        pair = (p[0], p[1])
                        if pair not in places:
                            places.append(pair)
            if not places:
                places = extract_places_from_title(msg, known_sg)
            if not places:
                continue
            sp = extract_species(msg)
            for sido, sg in places:
                rows.append((d, dis, sp, sido, sg, None, "재난문자"))
        time.sleep(0.3)
    log.info("국민안전24 재난문자: %d건 추출", len(rows))
    return rows


# ---------- 4. 중복 제거 및 묶기 ----------

def expand_recent_keys(recent):
    """기존 recent 항목에서 (질병키, 시도, 시군, 날짜) 집합을 뽑는다."""
    keys = []
    for r in recent:
        dk = dis_norm(r["dis"])
        d = datetime.date.fromisoformat(r["d"])
        for part in r["loc"].split(" · "):
            toks = part.split(" ", 1)
            sido = toks[0]
            if len(toks) == 1:
                keys.append((dk, sido, sido, d))
            else:
                for sg in toks[1].split("·"):
                    keys.append((dk, sido, sg.strip(), d))
    return keys


def is_dup(row, existing_keys):
    d_str, dis, _sp, sido, sg, _emd, src = row
    if src == "WADIS":
        return False
    d = datetime.date.fromisoformat(d_str)
    dk = dis_norm(dis)
    for edk, esido, esg, ed in existing_keys:
        if esido != sido or esg != sg:
            continue
        if abs((d - ed).days) > DEDUP_DAYS:
            continue
        if edk == dk:
            return True
        # H5 항원 확인은 같은 지역에 ±7일 내 고병원성 AI 확진이 있으면 중복(승격됨)
        if dk == "ai_h5" and edk == "ai":
            return True
    return False


def group_extra(rows):
    g = OrderedDict()
    for d, dis, sp, sido, sg, emd, src in rows:
        k = (d, dis, sp, src)
        e = g.setdefault(k, {"sg": OrderedDict(), "emd": []})
        e["sg"].setdefault(sido, [])
        if sg not in e["sg"][sido]:
            e["sg"][sido].append(sg)
        if emd and emd not in e["emd"]:
            e["emd"].append(emd)
    res = []
    for (d, dis, sp, src), e in g.items():
        loc = " · ".join(s if v == [s] else f"{s} {'·'.join(v)}" for s, v in e["sg"].items())
        r = {"d": d, "dis": dis, "sp": sp, "loc": loc, "src": src}
        if e["emd"]:
            r["emd"] = e["emd"]
        res.append(r)
    return res


def merge_sources(sources):
    existing = {s["url"] for s in sources}
    out = list(sources)
    for s in EXTRA_SOURCES:
        if s["url"] not in existing:
            out.append(s)
    return out


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    today = datetime.datetime.now(ZoneInfo("Asia/Seoul")).date()
    frm, to = (today - datetime.timedelta(days=DAYS)).isoformat(), today.isoformat()
    known_sg = load_known_sigungu()

    d = json.loads(DISEASE.read_text(encoding="utf-8"))
    # 기존 recent 중 KAHIS(src 없음)만 남기고 최근 30일 이내 필터링
    base_recent = [r for r in d.get("recent", []) if not r.get("src") and r["d"] >= frm]
    base_keys = expand_recent_keys(base_recent)

    extra_rows = []
    try:
        mafra_rows = fetch_mafra_rss(frm, known_sg)
        # 농식품부 보도자료 내부에서도 '고병원성 AI' 확진이 있으면 같은 지역 'H5형 AI 항원 확인' 제거
        confirmed_keys = base_keys + [
            (dis_norm(r[1]), r[3], r[4], datetime.date.fromisoformat(r[0]))
            for r in mafra_rows if dis_norm(r[1]) != "ai_h5"
        ]
        for r in mafra_rows:
            if not is_dup(r, confirmed_keys if dis_norm(r[1]) == "ai_h5" else base_keys):
                extra_rows.append(r)
    except Exception as e:
        log.warning("농식품부 RSS 수집 건너뜀(%s)", type(e).__name__)

    try:
        sms_rows = fetch_safekorea_sms(frm, to, known_sg)
        # KAHIS + 농식품부 속보에 이미 있는 건은 중복 제거
        so_far_keys = base_keys + [
            (dis_norm(r[1]), r[3], r[4], datetime.date.fromisoformat(r[0]))
            for r in extra_rows
        ]
        for r in sms_rows:
            if not is_dup(r, so_far_keys):
                extra_rows.append(r)
    except Exception as e:
        log.warning("국민안전24 재난문자 수집 건너뜀(%s)", type(e).__name__)

    try:
        extra_rows += fetch_wadis(frm, to)
    except Exception as e:
        log.warning("WADIS 수집 건너뜀(%s)", type(e).__name__)

    extra_grouped = group_extra(extra_rows)
    merged = sorted(base_recent + extra_grouped, key=lambda r: r["d"], reverse=True)

    print(f"총 {len(merged)}줄 (KAHIS {len(base_recent)} + 보강 {len(extra_grouped)})")
    for r in extra_grouped:
        print(f"  [{r['src']}] {r['d']} {r['dis']} ({r['sp']}) {r['loc']}", f"· 읍면동 {len(r.get('emd', []))}" if r.get("emd") else "")

    if "--dry" in sys.argv:
        return

    d["recent"] = merged
    d["sources"] = merge_sources(d.get("sources", []))
    tmp = DISEASE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, DISEASE)
    log.info("disease_status.json 보강 갱신 완료")


if __name__ == "__main__":
    main()
