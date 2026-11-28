import json

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import select

from . import serializers
from .clock import advance, get_now
from .database import get_db, init_db, session_scope
from .models import (
    Dish,
    DisposalTask,
    DiningSession,
    OrderLine,
    OrderRound,
    WorkItem,
)
from .schemas import (
    AdvanceIn,
    BatchCodeIn,
    ConfirmIn,
    DisposalConfirmIn,
    DowntimeIn,
    ItemIdsIn,
    JobIdsIn,
    LoginIn,
    ModifyLineIn,
    PlatingIn,
    PlatingReturnIn,
    ReworkIdIn,
    ScrapBatchIn,
    SessionIn,
)
from .security import current_staff, issue_token
from .seed import seed
from .services import domain, workshop
from .services.domain import DomainError, idem_get, idem_put

app = FastAPI(
    title="堂食点单与出餐协作平台 API",
    version="1.0.0",
    description="虚构菜单 + 模拟时钟；顾客确认后才生成厨房工作项，份级追踪预留/耗用/接手/送达。",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.on_event("startup")
def _startup():
    init_db()
    seed()


def _scope(staff) -> str:
    return f"staff:{staff.id}"


def _run_idempotent(db, key: str | None, scope: str, fn):
    """幂等：同 key 重放直接返回首次结果，不重复执行业务。"""
    cached = idem_get(db, key, scope)
    if cached:
        return cached
    try:
        result = fn()
    except DomainError:
        raise
    status = 200
    idem_put(db, key, scope, status, result if isinstance(result, dict) else {"ok": True}, get_now(db))
    return status, result


# ---------------- 鉴权 ----------------

@app.post("/api/auth/login", tags=["auth"])
def login(body: LoginIn, db=Depends(get_db)):
    from .models import Staff
    staff = db.scalar(select(Staff).where(Staff.username == body.username))
    if staff is None or staff.password != body.password:
        raise HTTPException(401, "账号或密码错误")
    return {"token": issue_token(staff.username), "staff": serializers.staff_out(staff)}


@app.get("/api/auth/me", tags=["auth"])
def me(staff=Depends(current_staff)):
    return serializers.staff_out(staff)


# ---------------- 时钟 ----------------

@app.get("/api/clock", tags=["clock"])
def clock(db=Depends(get_db)):
    return {"now": get_now(db)}


@app.post("/api/clock/advance", tags=["clock"])
def clock_advance(body: AdvanceIn, db=Depends(get_db)):
    ts = advance(db, body.seconds)
    # 推进后处理：到时组件自动做好、单组件整份转做好、组件批号等待上限报废、成品超时处置
    made = domain.auto_complete_due(db, ts)
    scrapped_batches = workshop.sweep_batch_timeouts(db, ts)
    disposed = domain.sweep_timeouts(db, ts)
    db.commit()
    return {
        "now": ts,
        "auto_ready": made["ready"],
        "scrapped_batch_ids": scrapped_batches,
        "timeout_disposal_item_ids": disposed,
    }


# ---------------- 菜单 ----------------

@app.get("/api/dishes", tags=["menu"])
def list_dishes(db=Depends(get_db)):
    dishes = db.scalars(select(Dish).order_by(Dish.code)).all()
    return [serializers.dish_out(d) for d in dishes]


# ---------------- 顾客：桌次与点单 ----------------

@app.post("/api/sessions", tags=["customer"])
def create_session(body: SessionIn, db=Depends(get_db)):
    s = domain.create_session(db, body.physical_table_no, get_now(db))
    db.commit()
    return serializers.session_out(db, s, get_now(db))


@app.get("/api/sessions", tags=["customer"])
def list_sessions(db=Depends(get_db)):
    rows = db.scalars(select(DiningSession).order_by(DiningSession.id.desc())).all()
    now = get_now(db)
    return [serializers.session_out(db, s, now) for s in rows]


@app.get("/api/sessions/{session_id}", tags=["customer"])
def get_session(session_id: int, db=Depends(get_db)):
    s = db.get(DiningSession, session_id)
    if s is None:
        raise HTTPException(404, "桌次不存在")
    return serializers.session_out(db, s, get_now(db))


@app.post("/api/sessions/{session_id}/confirm", tags=["customer"])
def confirm_order(
    session_id: int,
    body: ConfirmIn,
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    scope = f"customer:session:{session_id}"
    cached = idem_get(db, idempotency_key, scope)
    if cached:
        return cached[1]
    try:
        rnd = domain.confirm_order(db, session_id, body.model_dump(), get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    result = serializers.round_out(db, rnd)
    idem_put(db, idempotency_key, scope, 200, result, get_now(db))
    db.commit()
    return result


@app.post("/api/lines/{line_id}/cancel", tags=["customer"])
def cancel_line(
    line_id: int,
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    scope = f"customer:line:{line_id}:cancel"
    cached = idem_get(db, idempotency_key, scope)
    if cached:
        return cached[1]
    try:
        line = domain.cancel_line(db, line_id, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    result = serializers.line_out(db, line)
    idem_put(db, idempotency_key, scope, 200, result, get_now(db))
    db.commit()
    return result


@app.patch("/api/lines/{line_id}", tags=["customer"])
def modify_line(line_id: int, body: ModifyLineIn, db=Depends(get_db)):
    try:
        if body.qty is not None:
            line = domain.reduce_line(db, line_id, body.qty, get_now(db))
        elif body.remark is not None:
            line = db.get(OrderLine, line_id)
            if line is None:
                raise HTTPException(404, "点单行不存在")
            line.remark = body.remark
        else:
            raise HTTPException(422, "必须提供 qty 或 remark")
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    db.commit()
    return serializers.line_out(db, line)


@app.post("/api/lines/{line_id}/withdraw", tags=["manager"])
def withdraw_line(line_id: int, staff=Depends(current_staff), db=Depends(get_db)):
    if staff.role != "manager":
        raise HTTPException(403, "仅值班经理可撤行")
    try:
        out = domain.withdraw_line(db, line_id, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    db.commit()
    return out


# ---------------- 厨房 ----------------

@app.get("/api/kitchen/board", tags=["kitchen"])
def kitchen_board(staff=Depends(current_staff), db=Depends(get_db)):
    if staff.role != "chef":
        raise HTTPException(403, "仅厨师可查看厨房屏")
    items = db.scalars(
        select(WorkItem)
        .where(WorkItem.station == staff.station)
        .order_by(WorkItem.id)
    ).all()
    now = get_now(db)
    return {
        "station": staff.station,
        "now": now,
        "items": [serializers.item_out(db, i) for i in items],
    }


@app.post("/api/kitchen/start", tags=["kitchen"])
def kitchen_start(
    body: ItemIdsIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        out = domain.start_items(db, body.item_ids, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


@app.post("/api/kitchen/complete", tags=["kitchen"])
def kitchen_complete(
    body: ItemIdsIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        out = domain.complete_items(db, body.item_ids, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


# ---------------- 传菜 ----------------

@app.get("/api/runner/board", tags=["runner"])
def runner_board(staff=Depends(current_staff), db=Depends(get_db)):
    if staff.role != "runner":
        raise HTTPException(403, "仅传菜员可查看传菜屏")
    now = get_now(db)
    items = db.scalars(select(WorkItem).order_by(WorkItem.id)).all()
    relevant = [
        i for i in items
        if i.status in ("ready", "serving")
        and not (i.status == "ready" and i.held)
    ]
    mine = [i for i in items if i.status == "serving" and i.handed_by == staff.id]
    return {
        "now": now,
        "ready_to_take": [
            serializers.item_out(db, i) for i in relevant if i.status == "ready"
        ],
        "my_serving": [serializers.item_out(db, i) for i in mine],
    }


@app.post("/api/runner/handover", tags=["runner"])
def runner_handover(
    body: ItemIdsIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        out = domain.handover(db, body.item_ids, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


@app.post("/api/runner/serve", tags=["runner"])
def runner_serve(
    body: ItemIdsIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        out = domain.serve(db, body.item_ids, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


# ---------------- 处置与事件 ----------------

@app.get("/api/disposals", tags=["manager"])
def list_disposals(staff=Depends(current_staff), db=Depends(get_db)):
    if staff.role != "manager":
        raise HTTPException(403, "仅值班经理可查看处置事项")
    tasks = db.scalars(select(DisposalTask).order_by(DisposalTask.id.desc())).all()
    return [serializers.disposal_out(db, t) for t in tasks]


@app.post("/api/disposals/{task_id}/confirm", tags=["manager"])
def confirm_disposal(
    task_id: int,
    body: DisposalConfirmIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        t = domain.confirm_disposal(db, task_id, staff, get_now(db), body.note)
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    out = serializers.disposal_out(db, t)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


@app.get("/api/events", tags=["ops"])
def list_events(
    session_id: int | None = Query(default=None),
    limit: int = Query(default=100, le=500),
    db=Depends(get_db),
):
    from .models import EventLog
    q = select(EventLog).order_by(EventLog.id.desc()).limit(limit)
    if session_id is not None:
        q = select(EventLog).where(EventLog.session_id == session_id).order_by(
            EventLog.id.desc()
        ).limit(limit)
    rows = db.scalars(q).all()
    return [
        {"ts": e.ts, "kind": e.kind, "actor": e.actor,
         "session_id": e.session_id, "payload": json.loads(e.payload)}
        for e in rows
    ]


@app.post("/api/sessions/{session_id}/close", tags=["manager"])
def close_session(session_id: int, staff=Depends(current_staff), db=Depends(get_db)):
    if staff.role != "manager":
        raise HTTPException(403, "仅值班经理可关桌结账")
    try:
        s = domain.end_session(db, session_id, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    db.commit()
    return serializers.session_out(db, s, get_now(db))


@app.get("/api/health", tags=["ops"])
def health():
    return {"status": "ok"}


# ---------------- 跨工位制作与装盘工作区 ----------------

@app.get("/api/workshop/board", tags=["workshop"])
def workshop_board(
    station: str | None = Query(default=None),
    staff=Depends(current_staff),
    db=Depends(get_db),
):
    # 厨师默认只看本工位；经理/传菜员可传 station 或看全局
    view_station = staff.station if staff.role == "chef" and not station else station
    return workshop.workshop_board(db, view_station, get_now(db))


@app.get("/api/workshop/timeline", tags=["workshop"])
def workshop_timeline(
    session_id: int | None = Query(default=None),
    staff=Depends(current_staff),
    db=Depends(get_db),
):
    return {"now": get_now(db), "jobs": workshop.workshop_timeline(db, session_id, get_now(db))}


@app.get("/api/workshop/bench", tags=["workshop"])
def plating_bench_list(
    session_id: int | None = Query(default=None),
    staff=Depends(current_staff),
    db=Depends(get_db),
):
    return {"now": get_now(db), "targets": workshop.list_plating_targets(db, session_id, get_now(db))}


@app.get("/api/workshop/bench/{work_item_id}", tags=["workshop"])
def plating_bench_one(work_item_id: int, staff=Depends(current_staff), db=Depends(get_db)):
    item = db.get(WorkItem, work_item_id)
    if item is None:
        raise HTTPException(404, "工作项不存在")
    return workshop.plating_bench(db, item, get_now(db))


@app.post("/api/workshop/jobs/start", tags=["workshop"])
def workshop_start_jobs(
    body: JobIdsIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        out = workshop.start_jobs(db, body.job_ids, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


@app.post("/api/workshop/jobs/complete", tags=["workshop"])
def workshop_complete_jobs(
    body: JobIdsIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        out = workshop.complete_jobs(db, body.job_ids, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


@app.get("/api/workshop/batches", tags=["workshop"])
def workshop_batches(staff=Depends(current_staff), db=Depends(get_db)):
    from .models import ComponentBatch
    rows = db.scalars(select(ComponentBatch).order_by(ComponentBatch.id.desc())).all()
    now = get_now(db)
    return [workshop._batch_out(db, b, now) for b in rows]


@app.get("/api/workshop/batches/{batch_code}", tags=["workshop"])
def workshop_batch(batch_code: str, staff=Depends(current_staff), db=Depends(get_db)):
    try:
        b = workshop.get_batch(db, batch_code)
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    return workshop._batch_out(db, b, get_now(db))


@app.post("/api/workshop/batches/scrap", tags=["workshop"])
def workshop_scrap_batch(
    body: ScrapBatchIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        out = workshop.scrap_batch(db, body.batch_code, body.reason, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


@app.get("/api/workshop/reworks", tags=["workshop"])
def workshop_reworks(staff=Depends(current_staff), db=Depends(get_db)):
    from .models import ReworkTask
    rows = db.scalars(select(ReworkTask).order_by(ReworkTask.id.desc())).all()
    return [workshop._rework_out(db, r) for r in rows]


@app.post("/api/workshop/reworks/start", tags=["workshop"])
def workshop_start_rework(
    body: ReworkIdIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        out = workshop.start_rework(db, body.rework_id, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


@app.get("/api/workshop/plating/records", tags=["workshop"])
def workshop_plating_records(staff=Depends(current_staff), db=Depends(get_db)):
    rows = db.scalars(select(PlatingRecord).order_by(PlatingRecord.id.desc())).all()
    return [serializers.plating_record_out(db, r) for r in rows]


@app.get("/api/workshop/plating/returns", tags=["workshop"])
def workshop_plating_returns(staff=Depends(current_staff), db=Depends(get_db)):
    rows = workshop.list_failed_returns(db)
    return [serializers.plating_record_out(db, r) for r in rows]


@app.post("/api/workshop/plating/attempt", tags=["workshop"])
def workshop_plate(
    body: PlatingIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        out = workshop.attempt_plating(db, body.work_item_id, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


@app.post("/api/workshop/plating/returns/review", tags=["workshop"])
def workshop_review_return(
    body: PlatingReturnIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        out = workshop.review_plating_return(db, body.record_id, staff, get_now(db))
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out


@app.get("/api/workshop/downtimes", tags=["workshop"])
def workshop_downtimes(staff=Depends(current_staff), db=Depends(get_db)):
    now = get_now(db)
    return [
        {"id": d.id, "station": d.station, "start_at": d.start_at, "end_at": d.end_at,
         "reason": d.reason, "active": d.start_at <= now < d.end_at}
        for d in workshop.list_downtimes(db)
    ]


@app.post("/api/workshop/downtimes", tags=["workshop"])
def workshop_add_downtime(
    body: DowntimeIn,
    staff=Depends(current_staff),
    db=Depends(get_db),
    idempotency_key: str | None = Header(default=None),
):
    cached = idem_get(db, idempotency_key, _scope(staff))
    if cached:
        return cached[1]
    try:
        d = workshop.add_downtime(
            db, body.station, body.start_at, body.end_at, body.reason, staff, get_now(db)
        )
    except DomainError as e:
        raise HTTPException(e.status_code, e.detail)
    out = {"id": d.id, "station": d.station, "start_at": d.start_at, "end_at": d.end_at}
    idem_put(db, idempotency_key, _scope(staff), 200, out, get_now(db))
    db.commit()
    return out
