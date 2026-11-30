"""M3 印章登记表现层：印章台账、用章登记、归还。"""
from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from decorators import module_permission
from extensions import db
from models import Seal, SealUse
from domain import people_ops as rules
from services import people_ops_service as svc

bp = Blueprint("seals", __name__)


def _actor():
    return current_user.real_name or current_user.username


@bp.route("/seals")
@login_required
@module_permission("seal", "view")
def list_seals():
    return render_template(
        "seal_list.html",
        seals=svc.list_seals(),
        uses=svc.list_uses(request.args.get("seal_id", type=int)),
    )


@bp.route("/seals/new", methods=["GET", "POST"])
@login_required
@module_permission("seal", "edit")
def new_seal():
    if request.method == "GET":
        return render_template("seal_form.html", seal=None, form={},
                               default_no=svc.next_seal_no(),
                               statuses=rules.SEAL_STATUS)
    try:
        seal = svc.save_seal(request.form, _actor())
    except svc.ValidationError as e:
        flash(e.message, "error")
        return redirect(url_for("seals.new_seal"))
    flash(f"印章 {seal.name} 已登记", "success")
    return redirect(url_for("seals.list_seals"))


@bp.route("/seals/<int:sid>/edit", methods=["GET", "POST"])
@login_required
@module_permission("seal", "edit")
def edit_seal(sid):
    seal = db.session.get(Seal, sid) or abort(404)
    if request.method == "GET":
        return render_template("seal_form.html", seal=seal, form={},
                               default_no=seal.seal_no, statuses=rules.SEAL_STATUS)
    try:
        svc.save_seal(request.form, _actor(), seal=seal)
    except svc.ValidationError as e:
        flash(e.message, "error")
    else:
        flash("已保存", "success")
    return redirect(url_for("seals.list_seals"))


@bp.route("/seals/use/new", methods=["GET", "POST"])
@login_required
@module_permission("seal", "edit")
def new_use():
    if request.method == "GET":
        return render_template("seal_use_form.html", seals=svc.list_seals(),
                               default_no=svc.next_use_no())
    try:
        use = svc.record_use(request.form, current_user)
    except svc.ValidationError as e:
        flash(e.message, "error")
        return redirect(url_for("seals.new_use"))
    flash(f"用章 {use.use_no} 已登记", "success")
    return redirect(url_for("seals.list_seals"))


@bp.route("/seals/use/<int:uid>/return", methods=["POST"])
@login_required
@module_permission("seal", "edit")
def return_use(uid):
    use = db.session.get(SealUse, uid) or abort(404)
    try:
        svc.return_seal(use, _actor())
    except svc.ValidationError as e:
        flash(e.message, "error")
    else:
        flash("印章已归还", "success")
    return redirect(url_for("seals.list_seals"))
