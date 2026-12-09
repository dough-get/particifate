import json
import os
import re
import time
from datetime import datetime
from pathlib import Path
import xml.etree.ElementTree as ET
import requests

BASE_DIR = Path(__file__).resolve().parent

# 1) 국회 의안 API 엔드포인트
ASSEMBLY_API_ENDPOINT = "https://open.assembly.go.kr/portal/openapi/nknalejkafmvgzmpt"

# 2) 정부 입법예고 목록 / 상세 API 엔드포인트
GOV_NOTICE_LIST_URL = "https://opinion.lawmaking.go.kr/rest/ogLmPp.xml"
GOV_NOTICE_DETAIL_TEMPLATE = "https://opinion.lawmaking.go.kr/rest/ogLmPp/{lbic_id}.xml"

# 3) 정부 입법현황 목록 / 상세 API 엔드포인트
GOV_STATUS_LIST_URL = "https://www.lawmaking.go.kr/rest/govLmSts.xml"
GOV_STATUS_DETAIL_TEMPLATE = "https://www.lawmaking.go.kr/rest/govLmSts/{lbic_id}.xml"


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
def find_first_text(parent: ET.Element, candidates: list[str]) -> str:
    lower_map = {child.tag.lower(): child for child in parent}
    for name in candidates:
        elem = parent.find(name)
        if elem is None:
            elem = lower_map.get(name.lower())
        if elem is not None:
            text = clean_text("".join(elem.itertext()))
            if text:
                return text

    root_lower = {el.tag.lower(): el for el in parent.iter()}
    for name in candidates:
        elem = root_lower.get(name.lower())
        if elem is not None:
            text = clean_text("".join(elem.itertext()))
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


# 상세 XML에서 첨부파일(FileName, FileDownLink 등) 목록을 추출합니다.
def extract_files_from_xml(root: ET.Element) -> list[dict]:
    files = []
    seen_urls = set()

    # 쌍으로 반복되는 컨테이너 탐색
    for parent in root.iter():
        fn = find_first_text(parent, ["FileName", "fileName", "atchFileNm", "orgFileNm"])
        fu = find_first_text(parent, ["FileDownLink", "fileDownLink", "fileDownUrl", "atchFileUrl"])
        if fn and fu and fu not in seen_urls:
            seen_urls.add(fu)
            files.append({
                "category": "첨부파일",
                "name": fn,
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
    link_url = clean_text(rec.get("LINK_URL")) or "https://likms.assembly.go.kr/bill/main.do"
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


# 국회 오픈 API 목록을 페이지 단위로 나눠 최대 max_items(기본 500건)까지 가져옵니다.
def fetch_assembly_bills(api_key: str, max_items: int = 500, page_size: int = 100) -> list[dict]:
    if not api_key:
        return []

    result = []
    p_index = 1

    while len(result) < max_items:
        current_size = min(page_size, max_items - len(result))
        params = {
            "KEY": api_key,
            "Type": "xml",
            "pIndex": p_index,
            "pSize": current_size,
        }
        res = requests.get(ASSEMBLY_API_ENDPOINT, params=params, timeout=15)
        print(f"[국회 API] pIndex={p_index}, pSize={current_size}, 상태코드={res.status_code}")
        res.raise_for_status()

        rows = parse_xml_rows(res.text)
        if not rows:
            break

        for rec in rows:
            item = normalize_assembly_bill(rec, len(result) + 1)
            if item:
                result.append(item)
                if len(result) >= max_items:
                    break

        if len(rows) < current_size:
            break

        p_index += 1

    print(f"[국회 API] 수집 건수: {len(result)}")
    return result


# 단일 URL에서 상세 XML을 조회해 (상세 딕셔너리, 첨부파일 리스트)를 반환합니다.
def fetch_detail_xml(url: str, oc: str) -> tuple[dict, list[dict]]:
    res = requests.get(url, params={"OC": oc}, timeout=15)
    res.raise_for_status()
    root = ET.fromstring(res.text)

    ret_msg = find_first_text(root, ["retMsg"])
    if ret_msg and ret_msg != "200":
        return {}, []

    detail_dict = node_to_dict(root)
    files = extract_files_from_xml(root)
    return detail_dict, files


# 정부 입법예고 목록(<ApiList04Vo>)을 받은 뒤 유효한 lbicId마다 상세 정보를 조회해 병합합니다.
def fetch_gov_notice_list(
    oc: str,
    max_items: int = 100,
    page_size: int = 20,
    delay_sec: float = 0.05,
) -> list[dict]:
    if not oc:
        return []

    result = []
    seen_seqs = set()
    page_index = 1

    # 1단계: 목록 수집
    while len(result) < max_items:
        params = {"OC": oc, "pageIndex": page_index, "pageSize": page_size}
        res = requests.get(GOV_NOTICE_LIST_URL, params=params, timeout=20)
        print(f"[정부 입법예고 목록] pageIndex={page_index}, 상태코드={res.status_code}")
        res.raise_for_status()

        root = ET.fromstring(res.text)
        nodes = [el for el in root.iter() if el.tag.lower() == "apilist04vo"]
        if not nodes:
            break

        added_in_page = 0
        for node in nodes:
            title = find_first_text(node, ["lsNm", "lsNmKo"])
            if not title:
                continue

            seq = find_first_text(node, ["ogLmPpSeq"])
            dedup_key = seq or f"{title}|{find_first_text(node, ['pntcNo'])}"
            if dedup_key in seen_seqs:
                continue
            seen_seqs.add(dedup_key)

            dept = find_first_text(node, ["asndOfiNm", "cptOfiOrgNm"]) or "정부 소관"
            ls_cls = find_first_text(node, ["lsClsNm", "lsKndNm"])
            pntc_no = find_first_text(node, ["pntcNo"])
            st_yd = find_first_text(node, ["stYd"])
            ed_yd = find_first_text(node, ["edYd"])
            lbic_id = find_first_text(node, ["mappingLbicId", "lbicId"])
            ann_type = find_first_text(node, ["announceType"]) or "TYPE5"

            file_name = find_first_text(node, ["FileName", "fileName"])
            file_url = find_first_text(node, ["FileDownLink", "fileDownLink"])
            files = []
            if file_name or file_url:
                files.append({
                    "category": "법령안 파일",
                    "name": file_name or "법령안_첨부파일",
                    "url": file_url,
                })

            summary_parts = []
            if ls_cls:
                summary_parts.append(f"구분: {ls_cls}")
            if pntc_no:
                summary_parts.append(f"공고번호: {pntc_no}")
            if st_yd or ed_yd:
                summary_parts.append(f"예고기간: {st_yd or '-'} ~ {ed_yd or '-'}")
            summary = " | ".join(summary_parts) or "상세 내용은 국민참여입법센터에서 확인하세요."

            detail = node_to_dict(node)
            detail["sourceType"] = "입법예고"
            if lbic_id and lbic_id != "0":
                detail["lbicId"] = lbic_id

            link = (
                f"https://opinion.lawmaking.go.kr/rest/ogLmPp/{lbic_id}.xml"
                if (lbic_id and lbic_id != "0")
                else (
                    f"https://opinion.lawmaking.go.kr/rest/ogLmPp/{seq}/{lbic_id or '0'}/{ann_type}.html"
                    if seq
                    else "https://opinion.lawmaking.go.kr"
                )
            )

            result.append({
                "id": len(result) + 1,
                "source": "정부",
                "category": "입법예고",
                "title": title,
                "dept": dept,
                "dday": calc_dday(ed_yd),
                "endDate": ed_yd or "미정",
                "summary": summary,
                "url": link,
                "detail": detail,
                "files": files,
            })
            added_in_page += 1
            if len(result) >= max_items:
                break

        if added_in_page == 0:
            break
        page_index += 1

    # 2단계: 추출된 유효 lbicId마다 상세 XML 조회 후 병합
    detail_success = 0
    for item in result:
        lbic_id = clean_text(item["detail"].get("lbicId") or item["detail"].get("mappingLbicId"))
        if not lbic_id or lbic_id == "0":
            continue

        detail_url = GOV_NOTICE_DETAIL_TEMPLATE.format(lbic_id=lbic_id)
        try:
            detail_data, detail_files = fetch_detail_xml(detail_url, oc)
            if detail_data:
                item["detail"].update(detail_data)
                reason = clean_text(
                    detail_data.get("rrRsn")
                    or detail_data.get("essCts")
                    or detail_data.get("ogLmPpCts")
                    or detail_data.get("cts")
                )
                if reason:
                    item["summary"] = reason[:220] + ("..." if len(reason) > 220 else "")
                if detail_files:
                    existing_urls = {f["url"] for f in item["files"] if f.get("url")}
                    for df in detail_files:
                        if df["url"] not in existing_urls:
                            item["files"].append(df)
                detail_success += 1
        except Exception as exc:
            print(f"[정부 입법예고 상세] lbicId={lbic_id} 조회 실패: {exc}")

        if delay_sec > 0:
            time.sleep(delay_sec)

    print(f"[정부 입법예고] 목록 {len(result)}건 수집 / 상세 {detail_success}건 반영")
    return result


# 정부 입법현황 목록(<ApiList01Vo>)을 받은 뒤 각 lbicId마다 상세 정보를 조회해 병합합니다.
def fetch_gov_status_list(
    oc: str,
    max_items: int = 100,
    page_size: int = 20,
    delay_sec: float = 0.05,
) -> list[dict]:
    if not oc:
        return []

    result = []
    seen_ids = set()
    page_index = 1

    # 1단계: 목록 수집
    while len(result) < max_items:
        params = {"OC": oc, "pageIndex": page_index, "pageSize": page_size}
        res = requests.get(GOV_STATUS_LIST_URL, params=params, timeout=20)
        print(f"[정부 입법현황 목록] pageIndex={page_index}, 상태코드={res.status_code}")
        res.raise_for_status()

        root = ET.fromstring(res.text)
        nodes = [el for el in root.iter() if el.tag.lower() == "apilist01vo"]
        if not nodes:
            break

        added_in_page = 0
        for node in nodes:
            title = find_first_text(node, ["lsNmKo", "lsNm"])
            if not title:
                continue

            lbic_id = find_first_text(node, ["lbicId"])
            dedup_key = lbic_id or f"{title}|{find_first_text(node, ['lbPrcStsDt'])}"
            if dedup_key in seen_ids:
                continue
            seen_ids.add(dedup_key)

            dept = find_first_text(node, ["cptOfiOrgNm", "asndOfiNm"]) or "정부 소관"
            ls_knd = find_first_text(node, ["lsKndNm"])
            rr_fr = find_first_text(node, ["rrFrNm"])
            stage = find_first_text(node, ["lbPrcStsNm"]) or "입법현황"
            sts_dt = find_first_text(node, ["lbPrcStsDt"])

            summary_parts = []
            if ls_knd:
                summary_parts.append(f"법령구분: {ls_knd}")
            if rr_fr:
                summary_parts.append(f"제개정: {rr_fr}")
            if sts_dt:
                summary_parts.append(f"단계일: {sts_dt}")
            summary = " | ".join(summary_parts) or "입법현황 상세 정보를 확인하세요."

            detail = node_to_dict(node)
            detail["sourceType"] = "입법현황"
            link = (
                GOV_STATUS_DETAIL_TEMPLATE.format(lbic_id=lbic_id)
                if lbic_id
                else "https://www.lawmaking.go.kr"
            )

            result.append({
                "id": len(result) + 1,
                "source": "정부",
                "category": "입법현황",
                "title": title,
                "dept": dept,
                "dday": stage,
                "endDate": sts_dt or "-",
                "summary": summary,
                "url": link,
                "detail": detail,
                "files": [],
            })
            added_in_page += 1
            if len(result) >= max_items:
                break

        if added_in_page == 0:
            break
        page_index += 1

    # 2단계: 추출된 모든 lbicId마다 상세 XML 조회 후 병합
    detail_success = 0
    for idx, item in enumerate(result, start=1):
        lbic_id = clean_text(item["detail"].get("lbicId"))
        if not lbic_id or lbic_id == "0":
            continue

        detail_url = GOV_STATUS_DETAIL_TEMPLATE.format(lbic_id=lbic_id)
        try:
            detail_data, detail_files = fetch_detail_xml(detail_url, oc)
            if detail_data:
                item["detail"].update(detail_data)
                reason = clean_text(
                    detail_data.get("rrRsn")
                    or detail_data.get("essCts")
                    or detail_data.get("strCts")
                )
                if reason:
                    item["summary"] = reason[:220] + ("..." if len(reason) > 220 else "")
                if detail_files:
                    item["files"] = detail_files
                detail_success += 1
        except Exception as exc:
            print(f"[정부 입법현황 상세] ({idx}/{len(result)}) lbicId={lbic_id} 조회 실패: {exc}")

        if delay_sec > 0:
            time.sleep(delay_sec)

    print(f"[정부 입법현황] 목록 {len(result)}건 수집 / 상세 {detail_success}건 반영")
    return result


# 환경변수를 불러와 국회·정부 목록 및 lbicId 상세 정보를 수집하고 저장 건수를 출력합니다.
def main():
    load_env_file(str(BASE_DIR / ".env"))

    assembly_key = os.getenv("ASSEMBLY_API_KEY", "").strip()
    gov_oc = (os.getenv("GOV_API_OC") or os.getenv("GOV_API_KEY") or "").strip()

    print(f"[설정 확인] ASSEMBLY_API_KEY 존재: {bool(assembly_key)}, GOV_API_OC 존재: {bool(gov_oc)}")

    assembly_items = []
    gov_notice_items = []
    gov_status_items = []

    for label, target_list, fn in [
        ("국회 API", assembly_items, lambda: fetch_assembly_bills(assembly_key, max_items=500, page_size=100)),
        ("정부 입법예고", gov_notice_items, lambda: fetch_gov_notice_list(gov_oc, max_items=100, page_size=20)),
        ("정부 입법현황", gov_status_items, lambda: fetch_gov_status_list(gov_oc, max_items=100, page_size=20)),
    ]:
        try:
            target_list.extend(fn())
        except Exception as exc:
            print(f"[{label}] 수집 중 오류 발생: {exc}")

    combined = assembly_items + gov_notice_items + gov_status_items
    if not combined:
        print("저장할 데이터가 없습니다. .env의 인증키(ASSEMBLY_API_KEY, GOV_API_OC)를 확인해 주세요.")
        return

    for idx, bill in enumerate(combined, start=1):
        bill["id"] = idx

    out_path = BASE_DIR / "bill.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(combined, f, ensure_ascii=False, indent=2)

    print(
        f"bill.json 저장 완료 ({out_path}) - "
        f"총 {len(combined)}건 "
        f"(국회: {len(assembly_items)}건, 정부 입법예고: {len(gov_notice_items)}건, 정부 입법현황: {len(gov_status_items)}건)"
    )


if __name__ == "__main__":
    main()
