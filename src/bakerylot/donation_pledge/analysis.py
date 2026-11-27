from hashlib import sha256
from json import dumps


def plan(candidates, *, pickup_min: int):
    # 承诺量只取校准后销量上界之外、且未被折价核准或既有承诺占用的件数。
    lines, exclusions = [], []
    for candidate in sorted(candidates, key=lambda item: (item["station"], item["sku"], item["lot"])):
        base = {"lot": candidate["lot"], "station": candidate["station"], "sku": candidate["sku"],
                "available": candidate["available"], "sale_high": candidate["sale_high"],
                "markdown_held": candidate["markdown_held"]}
        if candidate["variance"]:
            exclusions.append({**base, "reason": "盘亏待核对"})
            continue
        if not candidate["calibrated"]:
            exclusions.append({**base, "reason": "缺校准样本"})
            continue
        if not candidate["in_support"]:
            exclusions.append({**base, "reason": "超出历史工况"})
            continue
        if pickup_min >= candidate["expiry"]:
            # 半开营业区间：取货分钟到达下架时刻即不入单。
            exclusions.append({**base, "reason": "取货时已下架"})
            continue
        pledged = max(0, candidate["available"] - candidate["sale_high"]
                      - candidate["markdown_held"] - candidate["pledged_hold"])
        if pledged:
            lines.append({**base, "pledged": pledged, "handed": 0, "outstanding": pledged})
        elif candidate["available"] <= candidate["sale_high"]:
            exclusions.append({**base, "reason": "正价可售完"})
        else:
            exclusions.append({**base, "reason": "折价核准占用"})
    return lines, exclusions


def note_id(day: int, pickup_min: int, lines) -> str:
    # 单号按内容确定：同一业务日、同一取货时刻、同一拆分必然得到同一单号。
    content = sorted([line["lot"], line["pledged"], line["markdown_held"]] for line in lines)
    payload = dumps({"day": day, "pickup_min": pickup_min, "lines": content},
                    ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return "DN-" + sha256(payload.encode("utf-8")).hexdigest()[:12]
