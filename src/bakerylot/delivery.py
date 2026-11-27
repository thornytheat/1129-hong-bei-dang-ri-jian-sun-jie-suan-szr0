from __future__ import annotations

import argparse
import json
import re
from hashlib import sha256
from pathlib import Path
from threading import Lock

from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge, UnsupportedMediaType

from .pipeline import run, policy
from .donation_pledge.service import PledgeBook

MODULES = (('bake_lots', '炉次流水'), ('waste_reconcile', '损耗核算'), ('leftover_curve', '余货拟合'), ('markdown_bands', '折价区间'), ('shelf_action', '促销限量'), ('drawer_close', '日结汇总'), ('donation_pledge', '捐赠承诺'))
application = Flask(__name__, static_folder="web/static", template_folder="web/templates")
application.config["MAX_CONTENT_LENGTH"] = 8192
application.json.sort_keys = False
_initial_snapshot = None
_initial_lock = Lock()
_pledge_book = PledgeBook()


def donation_book():
    return _pledge_book


def snapshot(capacity=None):
    day = policy()["day"]
    business_result = run(capacity, donation_holds=donation_book().holds(day),
                          donation_note=donation_book().current(day))
    if len(business_result["stages"]) != len(MODULES):
        raise RuntimeError("运行证据缺少业务环节")
    content = json.dumps(business_result, ensure_ascii=False, allow_nan=False, sort_keys=True)
    return {**business_result, "run_id": sha256(content.encode()).hexdigest()[:12]}


def initial_snapshot():
    global _initial_snapshot
    with _initial_lock:
        version = donation_book().version
        if _initial_snapshot is None or _initial_snapshot[0] != version:
            _initial_snapshot = (version, snapshot())
        return _initial_snapshot[1]


def parse_capacity(value):
    if type(value) is not int or not 1 <= value <= 100:
        raise ValueError("请输入 1 到 100 之间的整数")
    return value


@application.get("/")
def index():
    return render_template("index.html", modules=MODULES)


@application.get("/health")
def health():
    return jsonify(status="ok", service="bakerylot")


@application.get("/api/overview")
def overview():
    return jsonify(initial_snapshot())


@application.post("/api/scenario")
def scenario():
    try:
        body = request.get_json()
        if not isinstance(body, dict) or set(body) != {"capacity"}:
            raise ValueError("请提交仅包含 capacity 的 JSON 对象")
        capacity = parse_capacity(body["capacity"])
    except (BadRequest, UnsupportedMediaType, ValueError):
        return jsonify(code="INVALID_SCENARIO", message="请输入 1 到 100 之间的整数"), 400
    return jsonify(snapshot(capacity))


@application.get("/api/stages/<module>")
def stage_evidence(module):
    positions = {slug: index for index, (slug, _) in enumerate(MODULES)}
    if module not in positions or not re.fullmatch(r"[a-z_]+", module):
        return jsonify(code="UNKNOWN_STAGE", message="找不到该业务环节"), 404
    raw_capacity = request.args.get("capacity")
    try:
        result = initial_snapshot() if raw_capacity is None else snapshot(parse_capacity(int(raw_capacity)))
    except ValueError:
        return jsonify(code="INVALID_SCENARIO", message="请输入 1 到 100 之间的整数"), 400
    return jsonify(run_id=result["run_id"], **result["stages"][positions[module]])


@application.post("/api/donations/pledge")
def pledge_donation():
    body = request.get_json(silent=True)
    if body is None and request.data:
        return jsonify(code="INVALID_DONATION", message="请提交仅包含 capacity 的 JSON 对象"), 400
    body = body or {}
    try:
        if not isinstance(body, dict) or not set(body) <= {"capacity"}:
            raise ValueError("请提交仅包含 capacity 的 JSON 对象")
        capacity = parse_capacity(body["capacity"]) if "capacity" in body else None
    except ValueError:
        return jsonify(code="INVALID_DONATION", message="请输入 1 到 100 之间的整数"), 400
    book = donation_book()
    note = book.current(policy()["day"])
    created = False
    if note is None:
        note, created = book.issue(snapshot(capacity)["donation"])
    return jsonify(snapshot(note["capacity_yuan"])), 201 if created else 200


@application.post("/api/donations/confirm")
def confirm_donation():
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or set(body) != {"note"} or not isinstance(body.get("note"), str):
        return jsonify(code="INVALID_DONATION", message="请提交承诺单号"), 400
    note = donation_book().confirm(body["note"], posted_min=policy()["pickup_min"])
    if note is None:
        return jsonify(code="UNKNOWN_DONATION_NOTE", message="找不到该捐赠承诺单"), 404
    return jsonify(snapshot(note["capacity_yuan"]))


@application.errorhandler(RequestEntityTooLarge)
def request_too_large(_error):
    return jsonify(code="REQUEST_TOO_LARGE", message="请求内容超出 8 KiB"), 413


def main():
    parser = argparse.ArgumentParser(description="烘焙当日减损结算")
    commands = parser.add_subparsers(dest="command", required=True)
    evaluate = commands.add_parser("evaluate", help="执行本地样例并输出业务证据")
    evaluate.add_argument("--capacity", type=int)
    evaluate.add_argument("--output", type=Path)
    serve = commands.add_parser("serve", help="启动浏览服务")
    serve.add_argument("--port", type=int, default=8000)
    args = parser.parse_args()
    if args.command == "serve":
        from waitress import serve as serve_wsgi
        initial_snapshot()
        serve_wsgi(application, host="0.0.0.0", port=args.port)
        return
    try:
        capacity = parse_capacity(args.capacity) if args.capacity is not None else None
    except ValueError as error:
        parser.error(str(error))
    output = json.dumps(snapshot(capacity), ensure_ascii=False, indent=2, allow_nan=False)
    if args.output:
        args.output.write_text(output + "\n", encoding="utf-8")
    else:
        print(output)


if __name__ == "__main__":
    main()
