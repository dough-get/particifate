import json
import os
import re
from datetime import datetime
from pathlib import Path
import xml.etree.ElementTree as ET
import requests

# 1) 국회 API 요청 URL (발급 안내 페이지의 실제 엔드포인트로 교체)
ASSEMBLY_API_ENDPOINT = "https://open.assembly.go.kr/portal/openapi/CHANGE_ME"

# 2) 정부 입법현황 상세 조회 베이스 URL 및 조회 대상 lbicId 목록
GOV_STATUS_BASE_URL = "https://www.lawmaking.go.kr/rest/govLmSts"
DEFAULT_LBIC_IDS = [
    "2000000139607",
]
import json
import os
import re
from datetime import datetime
from pathlib import Path
import xml.etree.ElementTree as ET
import requests

# 1) 국회 API 요청 URL
ASSEMBLY_API_ENDPOINT = "https://open.assembly.go.kr/portal/openapi/CHANGE_ME"

# 2) 정부 입법현황 상세 조회 URL 및 조회할 lbicId 목록
GOV_STATUS_BASE_URL = "https://www.lawmaking.go.kr/rest/govLmSts"
DEFAULT_LBIC_IDS = [
    "2000000139607",
]

# 3) 정부 입법예고 상세 조회 URL 및 조회할 (ogLmPpSeq, mappingLbicId, announceType) 목록
GOV_NOTICE_DETAIL_BASE_URL = "https://www.lawmaking.go.kr/rest/ogLmPp"
DEFAULT_NOTICE_TARGETS = [
    # ("28212", "2000000141134", "TYPE5"),
]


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


def clean_text(raw) -> str:
    if raw is None:
        return ""
    no_tags = re.sub(r"<[^>]+>", " ", str(raw))
    return re.sub(r"\s+", " ", no_tags).strip()


def calc_dday(end_str: str) -> str:
    digits = "".join(ch for ch in (end_str or "") if ch.isdigit())
    if len(digits) < 8:
        return "진행중"
    try:
        end_dt = datetime.strptime(digits[:8], "%Y%m%d").date()
        diff = (end_dt - datetime.today().date()).days
        if diff < 0:
            return "마감"
        return "D-Day" if diff == 0 else f"D-{diff}"
    except ValueError:
        return "진행중"


def detect_source(api_origin: str, dept: str = "", proposer: str = "", proposer_kind: str = "") -> str:
    combined = f"{dept} {proposer} {proposer_kind}".strip()
    if api_origin == "assembly":
        return "국회"
    if "국회" in combined:
        return "국회"
    return "정부"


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


def parse_xml_rows(xml_text: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    rows = root.findall(".//row")
    return [{child.tag: (child.text or "") for child in row} for row in rows]


def parse_json_rows(data: dict) -> list[dict]:
    def find_rows(obj):
        if isinstance(obj, dict):
            if "row" in obj and isinstance(obj["row"], list):
                return obj["row"]
            for v in obj.values():
                found = find_rows(v)
                if found:
                    return found
        elif isinstance(obj, list):
            for item in obj:
                found = find_rows(item)
                if found:
                    return found
        return []

    return find_rows(data)


def normalize_assembly_bill(rec: dict, idx: int) -> dict | None:
    title = clean_text(rec.get("BILL_NAME"))
    if not title:
        return None

    committee = clean_text(rec.get("CURR_COMMITTEE"))
    proposer = clean_text(rec.get("PROPOSER"))
    proposer_kind = clean_text(rec.get("PROPOSER_KIND_CD"))
    end_date = clean_text(rec.get("NOTI_ED_DT")) or "미정"
    link_url = clean_text(rec.get("LINK_URL")) or "https://likms.assembly.go.kr/bill/main.do"

    dept = committee or proposer or "국회 소관"
    source = detect_source("assembly", dept=dept, proposer=proposer, proposer_kind=proposer_kind)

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
        "source": source,
        "category": "국회입법",
        "title": title,
        "dept": dept,
        "dday": calc_dday(end_date),
        "endDate": end_date,
        "summary": summary,
        "url": link_url,
        "detail": {
            "BILL_ID": clean_text(rec.get("BILL_ID")),
            "BILL_NO": clean_text(rec.get("BILL_NO")),
            "BILL_NAME": title,
            "AGE": clean_text(rec.get("AGE")),
            "PROPOSER_KIND_CD": proposer_kind,
            "CURR_COMMITTEE": committee,
            "NOTI_ED_DT": end_date,
            "LINK_URL": link_url,
            "PROPOSER": proposer,
            "CURR_COMMITTEE_ID": clean_text(rec.get("CURR_COMMITTEE_ID")),
        },
        "files": [],
    }


def fetch_assembly_bills(api_key: str, req_type: str = "xml", p_size: int = 20) -> list[dict]:
    if not api_key or "CHANGE_ME" in ASSEMBLY_API_ENDPOINT:
        return []

    params = {
        "KEY": api_key,
        "Type": req_type,
        "pIndex": 1,
        "pSize": p_size,
    }
    res = requests.get(ASSEMBLY_API_ENDPOINT, params=params, timeout=15)
    print("[국회 API] 요청 URL:", res.url)
    print("[국회 API] 상태코드:", res.status_code)
    res.raise_for_status()

    raw_rows = parse_json_rows(res.json()) if req_type == "json" else parse_xml_rows(res.text)
    result = []
    for rec in raw_rows:
        item = normalize_assembly_bill(rec, len(result) + 1)
        if item:
            result.append(item)
    print(f"[국회 API] 수집 건수: {len(result)}")
    return result


def collect_stage_items(
    root: ET.Element,
    list_tag: str,
    stage_tags: list[str],
    status_tags: list[str],
    label: str,
) -> tuple[list[str], list[dict]]:
    lines = []
    files = []

    containers = [el for el in root.iter() if el.tag.lower() == list_tag.lower()]
    for container in containers:
        item_nodes = list(container) if len(container) > 0 else [container]
        for idx, item in enumerate(item_nodes, start=1):
            stage_nm = find_first_text(item, stage_tags) or label
            status_txt = find_first_text(item, status_tags)

            if stage_nm or status_txt:
                lines.append(f"[{label} - {stage_nm}] {status_txt}".strip())

            file_pairs = [
                (["FileName", "fileName"], ["fileDownLinkUrl", "filedownlinkurl"]),
                (["FileName2", "fileName2"], ["fileDown2LinkUrl", "filedown2linkurl"]),
            ]
            for name_keys, url_keys in file_pairs:
                fname = find_first_text(item, name_keys)
                furl = find_first_text(item, url_keys)
                if fname or furl:
                    files.append({
                        "category": f"{label} ({stage_nm})",
                        "name": fname or f"{label}_첨부_{idx}",
                        "url": furl,
                    })

    return lines, files


def parse_gov_status_xml(xml_text: str, lbic_id: str, idx: int) -> dict | None:
    root = ET.fromstring(xml_text)

    title = find_first_text(root, ["lsNmKo", "lsNm"])
    if not title:
        return None

    card_id = find_first_text(root, ["lbicId"]) or lbic_id
    law_kind = find_first_text(root, ["lsKndCdNm"])
    rev_type = find_first_text(root, ["rrFrCdNm"])
    budget_yn = find_first_text(root, ["bgtAttdYn"])
    easy_law_yn = find_first_text(root, ["abYn"])
    ofi_nm = find_first_text(root, ["asndOfiCdNm"])
    dpt_nm = find_first_text(root, ["asndDptCdNm"])

    mgr_nm = find_first_text(root, ["MgrUsrNm", "mgrUsrNm"])
    mgr_tel = find_first_text(root, ["MgrUsrTelNo1", "mgrUsrTelNo1"])
    mgr_email = find_first_text(root, ["MgrUsrEmail", "mgrUsrEmail"])

    lm_pln_yn = find_first_text(root, ["lmPlnIncludeYn"])
    str_cts = find_first_text(root, ["StrCts", "strCts"])
    rr_rsn = find_first_text(root, ["rrRsn"])
    ess_cts = find_first_text(root, ["essCts"])

    dept = f"{ofi_nm} · {dpt_nm}" if (ofi_nm and dpt_nm) else (ofi_nm or dpt_nm or "소관 미상")
    source = detect_source("gov", dept=dept)

    draft_lines, draft_files = collect_stage_items(
        root, "dsImportList", ["lbPrcStsCdGrpNm"], ["lbPrcStst"], "법령안입안"
    )
    review_lines, review_files = collect_stage_items(
        root, "jsdImportList", ["rcvbFlClsCdNm"], ["lbSts"], "법령안심사"
    )
    delib_lines, delib_files = collect_stage_items(
        root, "GnrImportList", ["flClsCdNm"], ["lbSts"], "심사/의결"
    )

    all_progress = draft_lines + review_lines + delib_lines
    all_files = draft_files + review_files + delib_files

    latest_stage = "입법현황"
    if all_progress:
        m = re.match(r"^\[([^\]]+)\]", all_progress[-1])
        if m:
            latest_stage = m.group(1).split(" - ")[0]

    summary = rr_rsn or ess_cts or str_cts or "입법현황 상세 정보를 확인하세요."

    content_blocks = []
    if rr_rsn:
        content_blocks.append(f"[주요내용]\n{rr_rsn}")
    if ess_cts:
        content_blocks.append(f"[제개정이유]\n{ess_cts}")
    if str_cts:
        content_blocks.append(f"[정부입법계획·정비의견]\n{str_cts}")
    if all_progress:
        content_blocks.append("[추진경과 및 상태]\n" + "\n".join(all_progress))

    full_content = "\n\n".join(content_blocks) if content_blocks else summary

    return {
        "id": idx,
        "source": source,
        "category": "입법현황",
        "title": title,
        "dept": dept,
        "dday": latest_stage,
        "endDate": "-",
        "summary": summary,
        "url": f"{GOV_STATUS_BASE_URL}/{card_id}.html",
        "detail": {
            "ogLmPpSeq": card_id,
            "lsNm": title,
            "asndOfiNm": ofi_nm,
            "asndDptNm": dpt_nm,
            "lsClsNm": law_kind,
            "lmTpNm": rev_type,
            "bgtAttdYn": budget_yn,
            "abYn": easy_law_yn,
            "lmPlnIncludeYn": lm_pln_yn,
            "lmPpCts": full_content,
            "telNo": mgr_tel,
            "faxNo": "-",
            "email": mgr_email,
            "mgrUsrNm": mgr_nm,
        },
        "files": all_files,
    }


def fetch_gov_status_bills(oc: str, lbic_ids: list[str]) -> list[dict]:
    if not oc or not lbic_ids:
        return []

    result = []
    for lbic_id in lbic_ids:
        try:
            url = f"{GOV_STATUS_BASE_URL}/{lbic_id}.xml"
            res = requests.get(url, params={"OC": oc}, timeout=15)
            print(f"[입법현황 {lbic_id}] 상태코드:", res.status_code)
            res.raise_for_status()
            item = parse_gov_status_xml(res.text, lbic_id, len(result) + 1)
            if item:
                result.append(item)
            else:
                print(f"[입법현황 {lbic_id}] 법령안명 파싱 실패. 응답 앞부분:", res.text[:300])
        except Exception as exc:
            print(f"[입법현황 {lbic_id}] 오류:", exc)

    print(f"[입법현황 API] 수집 건수: {len(result)}")
    return result


def collect_notice_files(
    root: ET.Element,
    list_tag: str,
    name_tags: list[str],
    url_tags: list[str],
    category_label: str,
) -> list[dict]:
    files = []
    containers = [el for el in root.iter() if el.tag.lower() == list_tag.lower()]
    for container in containers:
        items = list(container) if len(container) > 0 else [container]
        for idx, item in enumerate(items, start=1):
            fname = find_first_text(item, name_tags)
            furl = find_first_text(item, url_tags)
            if fname or furl:
                files.append({
                    "category": category_label,
                    "name": fname or f"{category_label}_{idx}",
                    "url": furl,
                })
    return files


def parse_gov_notice_detail_xml(
    xml_text: str, seq: str, mapping_id: str, announce_type: str, idx: int
) -> dict | None:
    root = ET.fromstring(xml_text)

    title = find_first_text(root, ["lsNm"])
    if not title:
        return None

    notice_seq = find_first_text(root, ["ogLmPpSeq"]) or seq
    ofi_nm = find_first_text(root, ["asndOfiNm"])
    dpt_nm = find_first_text(root, ["asndDptNm"])
    lm_tp_nm = find_first_text(root, ["lmTpNm"])
    ls_cls_nm = find_first_text(root, ["lsClsNm"])
    st_yd = find_first_text(root, ["stYd"])
    ed_yd = find_first_text(root, ["edYd"])
    tel_no = find_first_text(root, ["telNo"])
    fax_no = find_first_text(root, ["faxNo"])
    email = find_first_text(root, ["email"])
    read_cnt = find_first_text(root, ["readCnt"])
    content = find_first_text(root, ["lmPpCts"])

    dept = f"{ofi_nm} · {dpt_nm}" if (ofi_nm and dpt_nm) else (ofi_nm or dpt_nm or "소관 미상")
    source = detect_source("gov", dept=dept)

    law_files = collect_notice_files(
        root, "ogLsFlList", ["FileName", "fileName"], ["FileDownUrl", "fileDownUrl"], "법령안 파일"
    )
    att_files = collect_notice_files(
        root, "ogLmPpFlList", ["flNm", "FlNm"], ["fileDownUrl", "FileDownUrl"], "첨부파일"
    )

    summary = content[:180] + ("..." if len(content) > 180 else "") if content else "입법예고 상세 내용을 확인하세요."

    return {
        "id": idx,
        "source": source,
        "category": "입법예고",
        "title": title,
        "dept": dept,
        "dday": calc_dday(ed_yd),
        "endDate": ed_yd or "미정",
        "summary": summary,
        "url": f"{GOV_NOTICE_DETAIL_BASE_URL}/{notice_seq}/{mapping_id}/{announce_type}.html",
        "detail": {
            "ogLmPpSeq": notice_seq,
            "lsNm": title,
            "asndOfiNm": ofi_nm,
            "asndDptNm": dpt_nm,
            "lmTpNm": lm_tp_nm,
            "lsClsNm": ls_cls_nm,
            "stYd": st_yd,
            "edYd": ed_yd,
            "telNo": tel_no,
            "faxNo": fax_no,
            "email": email,
            "readCnt": read_cnt,
            "lmPpCts": content,
        },
        "files": law_files + att_files,
    }


def fetch_gov_notice_details(oc: str, targets: list[tuple[str, str, str]]) -> list[dict]:
    if not oc or not targets:
        return []

    result = []
    for seq, mapping_id, announce_type in targets:
        try:
            url = f"{GOV_NOTICE_DETAIL_BASE_URL}/{seq}/{mapping_id}/{announce_type}.xml"
            res = requests.get(url, params={"OC": oc}, timeout=15)
            print(f"[입법예고 상세 {seq}/{mapping_id}/{announce_type}] 상태코드:", res.status_code)
            res.raise_for_status()
            item = parse_gov_notice_detail_xml(res.text, seq, mapping_id, announce_type, len(result) + 1)
            if item:
                result.append(item)
            else:
                print(f"[입법예고 상세 {seq}] 법령안명 파싱 실패. 응답 앞부분:", res.text[:300])
        except Exception as exc:
            print(f"[입법예고 상세 {seq}] 오류:", exc)

    print(f"[입법예고 상세 API] 수집 건수: {len(result)}")
    return result


def main():
    load_env_file(".env")

    assembly_key = os.getenv("ASSEMBLY_API_KEY", "").strip()
    gov_oc = (os.getenv("GOV_API_OC") or os.getenv("GOV_API_KEY") or "").strip()

    combined = []
    combined.extend(fetch_assembly_bills(assembly_key, req_type="xml", p_size=20))
    combined.extend(fetch_gov_status_bills(gov_oc, DEFAULT_LBIC_IDS))
    combined.extend(fetch_gov_notice_details(gov_oc, DEFAULT_NOTICE_TARGETS))

    if not combined:
        print("저장할 데이터가 없습니다. 인증키, API URL, 또는 대상 ID를 확인해 주세요.")
        return

    for idx, bill in enumerate(combined, start=1):
        bill["id"] = idx

    with open("bill.json", "w", encoding="utf-8") as f:
        json.dump(combined, f, ensure_ascii=False, indent=2)

    print(f"bill.json 저장 완료 (총 {len(combined)}건)")


if __name__ == "__main__":
    main()