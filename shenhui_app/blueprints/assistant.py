"""M9 AI 助手表现层：聊天页面 + 消息接口。AI 只查询、不写库。"""
from flask import Blueprint, jsonify, render_template, request
from flask_login import current_user, login_required

from services import assistant_service as svc
from services import ai_gateway
from utils.audit import write_log
from extensions import db
from utils.ai_ocr import AiError

bp = Blueprint("assistant", __name__)


@bp.route("/assistant")
@login_required
def chat_page():
    return render_template("assistant.html", ready=ai_gateway.available())


@bp.route("/assistant/message", methods=["POST"])
@login_required
def send_message():
    if not ai_gateway.available():
        return jsonify(ok=False, error="AI 助手未就绪，请让超级管理员在系统设置中配置对话 API。")
    message = (request.form.get("message") or "").strip()
    if not message:
        return jsonify(ok=False, error="请输入问题。")
    import json
    try:
        history = json.loads(request.form.get("history") or "[]")
    except (ValueError, TypeError):
        history = []
    meta = {}
    try:
        reply = svc.chat(message, history=history, meta=meta)
    except AiError as exc:
        return jsonify(ok=False, error=str(exc))
    except Exception as exc:  # noqa: BLE001
        return jsonify(ok=False, error=f"助手调用失败：{exc}")
    write_log("AI助手", "AI助手", None, f"问：{message[:100]}｜答：{reply[:120]}",
              operator=current_user.real_name or current_user.username, ip="本机")
    db.session.commit()
    return jsonify(ok=True, reply=reply, elapsed=meta.get("elapsed", 0))
