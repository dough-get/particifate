from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
import re
from datetime import datetime
from pathlib import Path
import xml.etree.ElementTree as ET
import requests

BASE_DIR = Path(__file__).resolve().parent

# 1) 국회 의안 API 엔드포인트
ASSEMBLY_API_ENDPOINT = "https://open.assembly.go.kr/portal/openapi/nknalejkafmvgzmpt"

# 2) 정부 입법예고 목록 / 상세 API 엔드포인트 (ogLmPpSeq / mappingLbicId / announceType)
GOV_NOTICE_LIST_URL = "https://www.lawmaking.go.kr/rest/ogLmPp.xml"
GOV_NOTICE_DETAIL_TEMPLATES = [
    "https://www.lawmaking.go.kr/rest/ogLmPp.xml/{seq}/{mapping_id}/{ann_type}.xml"
  ]

FILE_NAME_TAGS = [
    "FileName", "fileName", "atchFileNm", "orgFileNm", "flNm", "atchFileName",
    "FileName2", "fileName2",
]
FILE_URL_TAGS = [
    "fileDownLinkUrl", "FileDownLink", "fileDownLink", "fileDownUrl",
    "fileDown2LinkUrl", "FileDown2Link", "fileDown2Link",
    "downUrl", "atchFileUrl", "flUrl", "fileUrl",
]


# .env 파일에서 환경변수를 읽어 현재 프로세스 환경변수(os.environ)에 주입합니다.
def load_env_file(env_path: str = ".env") -> None:
    path = Path(env_path)
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        raw = line.strip()
        if not raw or raw.startswith("#") or "=" not in raw:
            continue
        key, value = raw.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and os.getenv(key) is None:
            os.environ[key] = value


# HTML/XML 태그와 연속 공백을 제거해 깔끔한 한 줄 문자열로 정리합니다.
def clean_text(raw) -> str:
    if raw is None:
        return ""
    no_tags = re.sub(r"<[^>]+>", " ", str(raw))
    return re.sub(r"\s+", " ", no_tags).strip()


# URL 문자열의 앞뒤 공백과 제어문자를 제거합니다.
def clean_url(raw) -> str:
    if raw is None:
        return ""
    return re.sub(r"[\r\n\t]+", "", str(raw)).strip()


# '2026. 12. 9.' 또는 '20261209' 형태의 날짜 문자열에서 D-Day 라벨을 계산합니다.
def calc_dday(end_str: str) -> str:
    if not end_str:
        return "진행중"
    parts = re.findall(r"\d+", end_str)
    if len(parts) >= 3:
        yyyymmdd = f"{parts[0].zfill(4)}{parts[1].zfill(2)}{parts[2].zfill(2)}"
    else:
        digits = "".join(parts)
        if len(digits) < 8:
            return "진행중"
        yyyymmdd = digits[:8]

    try:
        end_dt = datetime.strptime(yyyymmdd, "%Y%m%d").date()
        diff = (end_dt - datetime.today().date()).days
        if diff < 0:
            return "마감"
        return "D-Day" if diff == 0 else f"D-{diff}"
    except ValueError:
        return "진행중"


# XML 요소에서 후보 태그명 중 첫 번째로 값이 있는 텍스트를 찾습니다.
def find_first_text(parent: ET.Element, candidates: list[str], is_url: bool = False) -> str:
    lower_map = {child.tag.lower(): child for child in parent}
    for name in candidates:
        elem = parent.find(name)
        if elem is None:
            elem = lower_map.get(name.lower())
        if elem is not None:
            raw_joined = "".join(elem.itertext())
            text = clean_url(raw_joined) if is_url else clean_text(raw_joined)
            if text:
                return text
    return ""


# XML 노드의 하위 리프 태그들을 {태그명: 정리된텍스트} 딕셔너리로 변환합니다.
def node_to_dict(node: ET.Element) -> dict:
    result = {}
    for el in node.iter():
        if len(list(el)) == 0:
            val = clean_text(el.text)
            if val and el.tag not in result:
                result[el.tag] = val
    return result


# 상세 XML에서 첨부파일 목록을 추출합니다.
def extract_files_from_xml(root: ET.Element) -> list[dict]:
    files = []
    seen_urls = set()

    for parent in root.iter():
        step_label = find_first_text(
            parent,
            ["lbPrcStsCdGrpNm", "rcvbFlClsCdNm", "flClsCdNm", "category"],
        ) or "첨부파일"

        pairs = [
            (["FileName", "fileName", "atchFileNm", "orgFileNm", "flNm", "atchFileName"],
             ["fileDownLinkUrl", "FileDownLink", "fileDownLink", "fileDownUrl", "downUrl", "atchFileUrl", "flUrl", "fileUrl"]),
            (["FileName2", "fileName2"],
             ["fileDown2LinkUrl", "FileDown2Link", "fileDown2Link"]),
        ]
        for name_tags, url_tags in pairs:
            fn = find_first_text(parent, name_tags, is_url=False)
            fu = find_first_text(parent, url_tags, is_url=True)
            if fu and fu not in seen_urls:
                seen_urls.add(fu)
                files.append({
                    "category": step_label,
                    "name": fn or "법령_첨부파일",
                    "url": fu,
                })

    return files


# 국회 API XML 응답 문자열을 파싱해 <row> 요소들을 딕셔너리 리스트로 변환합니다.
def parse_xml_rows(xml_text: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    rows = root.findall(".//row")
    return [{child.tag: clean_text("".join(child.itertext())) for child in row} for row in rows]


# 국회 의안 원본 레코드를 대시보드 공통 스키마(dict)로 정규화합니다.
def normalize_assembly_bill(rec: dict, idx: int) -> dict | None:
    title = clean_text(rec.get("BILL_NAME"))
    if not title:
        return None

    committee = clean_text(rec.get("CURR_COMMITTEE"))
    proposer = clean_text(rec.get("PROPOSER"))
    end_date = clean_text(rec.get("NOTI_ED_DT")) or "미정"
    link_url = clean_url(rec.get("LINK_URL")) or "https://likms.assembly.go.kr/bill/main.do"
    dept = committee or proposer or "국회 소관"

    summary_parts = []
    if proposer:
        summary_parts.append(f"제안자: {proposer}")
    if committee:
        summary_parts.append(f"소관위: {committee}")
    if clean_text(rec.get("BILL_NO")):
        summary_parts.append(f"의안번호: {clean_text(rec.get('BILL_NO'))}")
    summary = " | ".join(summary_parts) or "상세 내용은 국회 의안정보시스템에서 확인하세요."

    return {
        "id": idx,
        "source": "국회",
        "category": "국회입법",
        "title": title,
        "dept": dept,
        "dday": calc_dday(end_date),
        "endDate": end_date,
        "summary": summary,
        "url": link_url,
        "detail": rec,
        "files": [],
    }


# 국회 오픈 API 목록을 페이지 단위로 나눠 최대 max_items(기본 10000건), page_size(기본 1000건)씩 가져옵니다.
def fetch_assembly_bills(api_key: str, max_items: int = 10000, page_size: int = 1000) -> list[dict]:
    if not api_key:
        return []

    result = []
    seen_keys = set()
    p_index = 1

    while len(result) < max_items:
        current_size = min(page_size, max_items - len(result))
        params = {
            "KEY": api_key,
            "Type": "xml",
            "pIndex": p_index,
            "pSize": current_size,
        }
        res = requests.get(ASSEMBLY_API_ENDPOINT, params=params, timeout=20)
        print(f"[국회 API] pIndex={p_index}, pSize={current_size}, 상태코드={res.status_code}")
        res.raise_for_status()

        rows = parse_xml_rows(res.text)
        if not rows:
            break

        added = 0
        for rec in rows:
            dedup_key = clean_text(rec.get("BILL_ID") or rec.get("BILL_NO") or rec.get("BILL_NAME"))
            if dedup_key and dedup_key in seen_keys:
                continue
            if dedup_key:
                seen_keys.add(dedup_key)

            item = normalize_assembly_bill(rec, len(result) + 1)
            if item:
                result.append(item)
                added += 1
                if len(result) >= max_items:
                    break

        if added == 0:
            break

        p_index += 1

    print(f"[국회 API] 수집 건수: {len(result)}")
    return result


# 입법예고 단건 상세 조회 워커
def _fetch_single_notice_detail(idx: int, stub: dict, oc: str) -> tuple[int, str, dict, list[dict], str | None]:
    seq = stub["ogLmPpSeq"]
    mapping_id = stub["mappingLbicId"]
    ann_type = stub["announceType"]
    default_url = GOV_NOTICE_DETAIL_TEMPLATES[0].format(
        seq=seq, mapping_id=mapping_id, ann_type=ann_type
    )

    last_err = None
    for tmpl in GOV_NOTICE_DETAIL_TEMPLATES:
        url = tmpl.format(seq=seq, mapping_id=mapping_id, ann_type=ann_type)
        try:
            res = requests.get(url, params={"OC": oc}, timeout=12)
            if res.status_code != 200:
                continue
            root = ET.fromstring(res.text)
            detail_dict = node_to_dict(root)
            files = extract_files_from_xml(root)
            if detail_dict or files:
                return idx, url, detail_dict, files, None
        except Exception as exc:
            last_err = f"{seq}/{mapping_id}/{ann_type} 조회 실패: {exc}"

    return idx, default_url, {}, [], last_err


# [입법예고] 1단계: ogLmPpSeq / mappingLbicId / announceType 추출 -> 2단계: 병렬 상세 조회 및 반영
def fetch_gov_notices_separated(
    oc: str,
    max_items: int = 10000,
    page_size: int = 1000,
    max_workers: int = 20,
) -> list[dict]:
    if not oc:
        return []

    stubs = []
    seen_keys = set()
    page_index = 1

    while len(stubs) < max_items:
        req_size = min(page_size, max_items - len(stubs))
        res = requests.get(
            GOV_NOTICE_LIST_URL,
            params={"OC": oc, "pageIndex": page_index, "pageSize": req_size},
            timeout=25,
        )
        print(f"[입법예고 목록] pageIndex={page_index}, pageSize={req_size}, 상태코드={res.status_code}")
        res.raise_for_status()

        root = ET.fromstring(res.text)
        nodes = [el for el in root.iter() if el.tag.lower() == "apilist04vo"]
        if not nodes:
            break

        added = 0
        for node in nodes:
            seq = find_first_text(node, ["ogLmPpSeq"])
            mapping_id = find_first_text(node, ["mappingLbicId", "lbicId"]) or "0"
            ann_type = find_first_text(node, ["announceType"]) or "TYPE5"
            title = find_first_text(node, ["lsNm", "lsNmKo"])

            if not seq or not title:
                continue

            dedup_key = f"{seq}|{mapping_id}|{ann_type}"
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)

            stubs.append({
                "ogLmPpSeq": seq,
                "mappingLbicId": mapping_id,
                "announceType": ann_type,
                "listData": node_to_dict(node),
            })
            added += 1
            if len(stubs) >= max_items:
                break

        if added == 0:
            break
        page_index += 1

    print(f"[입법예고 1단계] 추출된 대상(seq/mappingLbicId/announceType): {len(stubs)}건")

    detail_map = {}
    detail_ok = 0
    total = len(stubs)

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(_fetch_single_notice_detail, i, stub, oc): i
            for i, stub in enumerate(stubs, start=1)
        }
        done_count = 0
        for future in as_completed(futures):
            done_count += 1
            i, fetched_url, detail_data, detail_files, err = future.result()
            if err:
                print(f"[입법예고 상세] ({i}/{total}) {err}")
            if detail_data or detail_files:
                detail_ok += 1
            detail_map[i] = (fetched_url, detail_data, detail_files)
            if done_count % 100 == 0 or done_count == total:
                print(f"[입법예고 상세] 진행: {done_count}/{total}건 (상세 반영 {detail_ok}건)")

    items = []
    for idx, stub in enumerate(stubs, start=1):
        seq = stub["ogLmPpSeq"]
        mapping_id = stub["mappingLbicId"]
        ann_type = stub["announceType"]

        merged = dict(stub["listData"])
        merged["ogLmPpSeq"] = seq
        merged["mappingLbicId"] = mapping_id
        merged["announceType"] = ann_type
        merged["sourceType"] = "입법예고"

        default_url = GOV_NOTICE_DETAIL_TEMPLATES[0].format(
            seq=seq, mapping_id=mapping_id, ann_type=ann_type
        )
        fetched_url, detail_data, detail_files = detail_map.get(idx, (default_url, {}, []))
        if detail_data:
            merged.update(detail_data)
        final_url = fetched_url or default_url

        title = clean_text(merged.get("lsNm") or merged.get("lsNmKo"))
        if not title:
            continue

        dept = clean_text(merged.get("asndOfiNm") or merged.get("cptOfiOrgNm")) or "정부 소관"
        ed_yd = clean_text(merged.get("edYd"))
        st_yd = clean_text(merged.get("stYd"))
        ls_cls = clean_text(merged.get("lsClsNm") or merged.get("lsKndNm"))
        pntc_no = clean_text(merged.get("pntcNo"))

        reason = clean_text(
            merged.get("rrRsn")
            or merged.get("essCts")
            or merged.get("ogLmPpCts")
            or merged.get("cts")
        )
        if reason:
            summary = reason[:220] + ("..." if len(reason) > 220 else "")
        else:
            parts = [
                p
                for p in [
                    f"구분: {ls_cls}" if ls_cls else "",
                    f"공고번호: {pntc_no}" if pntc_no else "",
                    f"예고기간: {st_yd or '-'} ~ {ed_yd or '-'}" if (st_yd or ed_yd) else "",
                ]
                if p
            ]
            summary = " | ".join(parts) or "입법예고 상세 정보"

        files = []
        seen_urls = set()

        fn = ""
        for tag in FILE_NAME_TAGS:
            if merged.get(tag):
                fn = clean_text(merged.get(tag))
                break

        fu = ""
        for tag in FILE_URL_TAGS:
            if merged.get(tag):
                fu = clean_url(merged.get(tag))
                break

        if fn or fu:
            files.append({"category": "법령안 파일", "name": fn or "법령안_첨부파일", "url": fu})
            if fu:
                seen_urls.add(fu)
        for df in detail_files:
            df_url = clean_url(df.get("url"))
            if df_url and df_url not in seen_urls:
                seen_urls.add(df_url)
                files.append({
                    "category": df.get("category") or "첨부파일",
                    "name": df.get("name") or "법령_첨부파일",
                    "url": df_url,
                })

        items.append({
            "id": len(items) + 1,
            "source": "정부",
            "category": "입법예고",
            "title": title,
            "dept": dept,
            "dday": calc_dday(ed_yd),
            "endDate": ed_yd or "미정",
            "summary": summary,
            "url": final_url,
            "detail": merged,
            "files": files,
        })

    print(f"[입법예고 2단계] 최종 반영: {len(items)}건 (상세 XML 반영 {detail_ok}건)")
    return items


def main():
    load_env_file(str(BASE_DIR / ".env"))

    assembly_key = os.getenv("ASSEMBLY_API_KEY", "").strip()
    gov_oc = (os.getenv("GOV_API_OC") or os.getenv("GOV_API_KEY") or "").strip()

    print(f"[설정 확인] ASSEMBLY_API_KEY={bool(assembly_key)}, GOV_API_OC={bool(gov_oc)}")

    assembly_items = []
    notice_items = []

    try:
        assembly_items = fetch_assembly_bills(assembly_key, max_items=10000, page_size=1000)
    except Exception as exc:
        print(f"[국회 API] 오류 발생: {exc}")

    try:
        notice_items = fetch_gov_notices_separated(gov_oc, max_items=10000, page_size=1000, max_workers=20)
    except Exception as exc:
        print(f"[정부 입법예고] 오류 발생: {exc}")

    combined = assembly_items + notice_items
    if not combined:
        print("저장할 데이터가 없습니다.")
        return

    for idx, bill in enumerate(combined, start=1):
        bill["id"] = idx

    out_path = BASE_DIR / "bill.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(combined, f, ensure_ascii=False, indent=2)

    print(
        f"bill.json 저장 완료 ({out_path}) -> "
        f"총 {len(combined)}건 "
        f"(국회: {len(assembly_items)}건, 정부 입법예고: {len(notice_items)}건)"
    )


if __name__ == "__main__":
    main()
