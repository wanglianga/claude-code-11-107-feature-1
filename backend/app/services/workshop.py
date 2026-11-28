"""跨工位制作与装盘工作区领域服务。

模型要点：
- 每道整菜的每一份 = 一个 WorkItem；按菜谱派生若干 ComponentJob（主件/配件，跨工位）。
- 组件做好后生成实体批号 ComponentBatch，持有剩余数量、做好时刻与等待截止；批号绑定本订单，不跨订单合锅。
- 装盘必须按菜谱同时领齐主配件：按批号行锁领用，一件不能进两盘；失败登记已用/未用，未用退回复核。
- 报废留去向并生成补做项；耗掉的原料不返库存，已装盘领用不随取消复活。
"""
import json

from sqlalchemy import select

from ..clock import get_now
from ..models import (
    ComponentBatch,
    ComponentJob,
    Dish,
    DisposalTask,
    OrderLine,
    PlatingRecord,
    PlatingUsage,
    RecipeComponent,
    ReworkTask,
    StationDowntime,
    WorkItem,
)
from .domain import (
    ACTIVE_ITEM_STATES,
    CANCELLED,
    DISPOSAL,
    DomainError,
    QUEUED,
    log_event,
)

# 组件任务状态
JOB_QUEUED, JOB_COOKING, JOB_DONE, JOB_SCRAPPED, JOB_CANCELLED = (
    "queued",
    "cooking",
    "done",
    "scrapped",
    "cancelled",
)
# 批号状态
BATCH_HELD, BATCH_CONSUMED, BATCH_SCRAPPED, BATCH_RETURNED = (
    "held",
    "consumed",
    "scrapped",
    "returned",
)
# 装盘记录状态
PLATE_FAILED, PLATE_REVIEWED, PLATE_SUCCESS = "failed", "reviewed", "success"
# 领用明细状态
USE_HELD, USE_CONSUMED, USE_RETURNED = "held", "consumed", "returned"
# 补做状态
RW_OPEN, RW_IN_PROGRESS, RW_DONE = "open", "in_progress", "done"


# ---------------- 菜谱与派生 ----------------

def recipe_of(db, dish_code: str) -> list[RecipeComponent]:
    rows = db.scalars(
        select(RecipeComponent)
        .where(RecipeComponent.dish_code == dish_code)
        .order_by(RecipeComponent.seq, RecipeComponent.id)
    ).all()
    if not rows:
        raise DomainError(500, f"菜品 {dish_code} 缺少菜谱组件定义")
    return rows


def is_multi_component(db, dish_code: str) -> bool:
    return len(recipe_of(db, dish_code)) > 1


def _dish_of_component(db, component_code: str) -> str | None:
    rc = db.scalar(select(RecipeComponent).where(
        RecipeComponent.component_code == component_code))
    return rc.dish_code if rc else None


def consume_single_component_batches(db, item: WorkItem, ts: int):
    """单组件菜整份转待传时，其唯一组件即成品本身：批号直接记为用尽，不参与装盘/等待扫描。"""
    dish_code = _dish_code(db, item)
    if is_multi_component(db, dish_code):
        return
    batches = db.scalars(select(ComponentBatch).where(
        ComponentBatch.session_id == item.session_id,
        ComponentBatch.line_id == item.line_id,
        ComponentBatch.status == BATCH_HELD,
    )).all()
    for b in batches:
        if b.remaining_qty > 0 and b.reserved_qty == 0:
            b.remaining_qty = 0
            b.status = BATCH_CONSUMED


def ensure_jobs_for_work_item(db, item: WorkItem) -> list[ComponentJob]:
    """确认下单时按菜谱为该份派生组件任务（幂等：已存在则直接返回）。"""
    existing = db.scalars(
        select(ComponentJob).where(ComponentJob.work_item_id == item.id)
    ).all()
    if existing:
        return existing
    jobs = []
    for rc in recipe_of(db, _dish_code(db, item)):
        job = ComponentJob(
            code=f"CJ-{item.code}-{rc.component_code}",
            work_item_id=item.id,
            line_id=item.line_id,
            session_id=item.session_id,
            round_id=item.round_id,
            dish_code=rc.dish_code,
            component_code=rc.component_code,
            component_name=rc.component_name,
            role=rc.role,
            station=rc.station,
            cook_seconds=rc.cook_seconds,
            max_wait_seconds=rc.max_wait_seconds,
            qty_per_plate=rc.qty_per_plate,
            seq=rc.seq,
            status=JOB_QUEUED,
        )
        db.add(job)
        jobs.append(job)
    db.flush()
    return jobs


def _dish_code(db, item: WorkItem) -> str:
    return db.get(OrderLine, item.line_id).dish_code


# ---------------- 工位停用 ----------------

def station_is_down(db, station: str, ts: int) -> StationDowntime | None:
    return db.scalar(
        select(StationDowntime).where(
            StationDowntime.station == station,
            StationDowntime.start_at <= ts,
            StationDowntime.end_at > ts,
        )
    )


def add_downtime(db, station: str, start_at: int, end_at: int, reason: str,
                 staff, ts: int) -> StationDowntime:
    if staff.role != "manager":
        raise DomainError(403, "仅值班经理可设置工位停用")
    if end_at <= start_at:
        raise DomainError(422, "停用结束时刻必须晚于开始时刻")
    dt = StationDowntime(
        station=station, start_at=start_at, end_at=end_at,
        reason=reason, created_by=staff.id, created_at=ts,
    )
    db.add(dt)
    log_event(db, ts, "station.downtime", staff.username, None,
              {"station": station, "start_at": start_at, "end_at": end_at, "reason": reason})
    db.flush()
    return dt


def list_downtimes(db) -> list[StationDowntime]:
    return db.scalars(
        select(StationDowntime).order_by(StationDowntime.id.desc())
    ).all()


# ---------------- 组件制作 ----------------

def _lock_job(db, job_id: int) -> ComponentJob:
    job = db.scalar(select(ComponentJob).where(ComponentJob.id == job_id).with_for_update())
    if job is None:
        raise DomainError(404, f"组件任务 {job_id} 不存在")
    return job


def start_jobs(db, job_ids: list[int], staff, ts: int) -> dict:
    if staff.role != "chef":
        raise DomainError(403, "仅厨师可开做组件")
    started, skipped = [], []
    for job_id in job_ids:
        job = _lock_job(db, job_id)
        if job.station != staff.station:
            raise DomainError(
                403,
                f"厨师 {staff.name} 属 {staff.station} 工位，不能操作 {job.station} 工位的 {job.code}",
            )
        if job.status == JOB_COOKING:
            skipped.append({"code": job.code, "reason": "已在制作中，重复回执不产生新任务"})
            continue
        if job.status != JOB_QUEUED:
            raise DomainError(409, f"{job.code} 状态为 {job.status}，不能开做")
        down = station_is_down(db, job.station, ts)
        if down is not None:
            raise DomainError(
                409,
                f"{job.station} 工位在 {down.start_at}-{down.end_at} 临时停用（{down.reason}），"
                f"此刻不能开做 {job.code}",
            )
        job.status = JOB_COOKING
        job.started_by = staff.id
        job.started_at = ts
        job.cook_due_at = ts + job.cook_seconds
        _consume_item_once(db, job, staff, ts)
        started.append({"code": job.code, "due_at": job.cook_due_at})
        log_event(db, ts, "component.started", staff.username, job.session_id,
                  {"code": job.code, "component": job.component_code, "station": job.station})
    return {"started": started, "skipped": skipped}


def _consume_item_once(db, job: ComponentJob, staff, ts: int):
    """该份任一组件首次开做时，整菜预留转实际耗用（只转一次），并把工作项置为制作中。"""
    item = db.get(WorkItem, job.work_item_id)
    if item.status != QUEUED:
        return
    dish = db.scalar(select(Dish).where(Dish.code == _dish_code(db, item)).with_for_update())
    dish.reserved -= 1
    dish.consumed += 1
    item.status = "cooking"
    item.started_at = ts
    item.started_by = staff.id
    log_event(db, ts, "item.started", staff.username, item.session_id,
              {"code": item.code, "station": item.station, "via": "component",
               "component": job.component_code})


def _next_batch_code(db, component_code: str) -> str:
    count = db.query(ComponentBatch).filter(ComponentBatch.component_code == component_code).count()
    return f"LOT-{component_code}-{count + 1}"


def complete_jobs(db, job_ids: list[int], staff, ts: int, actor: str = "chef") -> dict:
    """组件做好：必须到耗时；同订单同组件的本次完成合并入一个实体批号持有。"""
    ready = []
    touched = []
    for job_id in job_ids:
        job = _lock_job(db, job_id)
        if staff is not None:
            if staff.role != "chef" or job.station != staff.station:
                raise DomainError(403, f"无权在 {job.station} 工位确认 {job.code} 做好")
        if job.status == JOB_DONE:
            ready.append(job.code)
            continue
        if job.status != JOB_COOKING:
            raise DomainError(409, f"{job.code} 状态为 {job.status}，不能确认做好")
        if ts < job.cook_due_at:
            raise DomainError(409, f"{job.code} 尚未到做好时刻（还需 {job.cook_due_at - ts} 秒）")
        touched.append(job)

    # 按 (订单, 行, 组件, 补做来源) 分组合并批号
    groups: dict[tuple, list[ComponentJob]] = {}
    for job in touched:
        key = (job.session_id, job.line_id, job.component_code, job.rework_task_id)
        groups.setdefault(key, []).append(job)

    for key, jobs in groups.items():
        session_id, line_id, component_code, rework_id = key
        first = jobs[0]
        qty = sum(j.qty_per_plate for j in jobs)
        batch = ComponentBatch(
            code=_next_batch_code(db, component_code),
            component_code=component_code,
            component_name=first.component_name,
            station=first.station,
            session_id=session_id,
            line_id=line_id,
            produced_qty=qty,
            remaining_qty=qty,
            reserved_qty=0,
            ready_at=ts,
            wait_deadline=ts + first.max_wait_seconds,
            status=BATCH_HELD,
            origin_rework_id=rework_id,
        )
        db.add(batch)
        db.flush()
        for job in jobs:
            job.status = JOB_DONE
            job.completed_at = ts
            job.completed_by = staff.id if staff else None
            job.batch_id = batch.id
            ready.append(job.code)
            log_event(db, ts, "component.ready", actor, job.session_id,
                      {"code": job.code, "batch": batch.code, "qty": job.qty_per_plate,
                       "wait_deadline": batch.wait_deadline})
        settle_rework_for_batch(db, batch, ts)
    return {"ready": ready}


def auto_complete_jobs(db, ts: int) -> dict:
    due = db.scalars(
        select(ComponentJob).where(
            ComponentJob.status == JOB_COOKING, ComponentJob.cook_due_at <= ts
        )
    ).all()
    if not due:
        return {"ready": []}
    return complete_jobs(db, [j.id for j in due], None, ts, actor="simulator")


# ---------------- 批号：扫码 / 报废 / 等待超时 ----------------

def get_batch(db, batch_code: str) -> ComponentBatch:
    batch = db.scalar(select(ComponentBatch).where(ComponentBatch.code == batch_code))
    if batch is None:
        raise DomainError(404, f"批号 {batch_code} 不存在")
    return batch


def scrap_batch(db, batch_code: str, reason: str, staff, ts: int) -> dict:
    """报废批号：登记去向、生成补做项与处置事项；耗用不返库存。"""
    if staff.role not in ("chef", "manager"):
        raise DomainError(403, "仅厨师/经理可报废组件批号")
    batch = db.scalar(
        select(ComponentBatch).where(ComponentBatch.code == batch_code).with_for_update()
    )
    if batch is None:
        raise DomainError(404, f"批号 {batch_code} 不存在")
    if batch.status != BATCH_HELD or batch.remaining_qty <= 0:
        raise DomainError(409, f"批号 {batch_code} 当前 {batch.status}，无实物可报废")
    if batch.reserved_qty > 0:
        raise DomainError(409, f"批号 {batch_code} 有 {batch.reserved_qty} 件装盘锁定中，先完成退回复核再报废")

    scrap_qty = batch.remaining_qty
    batch.status = BATCH_SCRAPPED
    batch.remaining_qty = 0
    batch.scrapped_at = ts
    batch.scrap_reason = reason or "手工报废"

    # 关联的组件任务标记报废（仍 done 的那些），并生成补做项
    jobs = db.scalars(
        select(ComponentJob).where(
            ComponentJob.batch_id == batch.id, ComponentJob.status == JOB_DONE
        )
    ).all()
    reworks = []
    seen_items = set()
    for job in jobs:
        job.status = JOB_SCRAPPED
        if job.work_item_id in seen_items:
            continue
        seen_items.add(job.work_item_id)
        rw = ReworkTask(
            code=f"RW-{db.query(ReworkTask).count() + 1}",
            work_item_id=job.work_item_id,
            line_id=job.line_id,
            session_id=job.session_id,
            round_id=job.round_id,
            component_code=job.component_code,
            component_name=job.component_name,
            station=job.station,
            qty_needed=job.qty_per_plate,
            reason="scrapped",
            status=RW_OPEN,
            created_at=ts,
            note=f"批号 {batch.code} 报废（{batch.scrap_reason}）需补做",
        )
        db.add(rw)
        db.flush()
        reworks.append(rw)
        # 处置事项留下去向
        db.add(DisposalTask(
            work_item_id=job.work_item_id,
            session_id=job.session_id,
            reason="component_scrapped",
            status="open",
            created_at=ts,
            note=f"组件 {job.component_code} 批号 {batch.code} 报废 {job.qty_per_plate} 件：{batch.scrap_reason}",
            component_code=job.component_code,
            batch_id=batch.id,
        ))
        log_event(db, ts, "component.scrapped", staff.username, job.session_id,
                  {"batch": batch.code, "component": job.component_code, "rework": rw.code})
    return {"batch": batch.code, "scrapped_qty": scrap_qty,
            "rework_codes": [r.code for r in reworks]}


def sweep_batch_timeouts(db, ts: int) -> list[int]:
    """时钟推进：超过等待上限的批号强制报废并补做。返回受影响批号 id。"""
    expired = db.scalars(
        select(ComponentBatch).where(
            ComponentBatch.status == BATCH_HELD,
            ComponentBatch.remaining_qty > 0,
            ComponentBatch.wait_deadline <= ts,
        ).with_for_update(skip_locked=True)
    ).all()
    out = []
    for batch in expired:
        if batch.reserved_qty > 0:
            # 锁定中的不强制报废，等装盘 attempt 收尾；下一轮再扫
            continue
        out.append(batch.id)
        scrap_qty = batch.remaining_qty
        batch.status = BATCH_SCRAPPED
        batch.remaining_qty = 0
        batch.scrapped_at = ts
        batch.scrap_reason = f"超过组件等待上限（截止 {batch.wait_deadline}）"
        jobs = db.scalars(
            select(ComponentJob).where(
                ComponentJob.batch_id == batch.id, ComponentJob.status == JOB_DONE
            )
        ).all()
        seen = set()
        for job in jobs:
            job.status = JOB_SCRAPPED
            if job.work_item_id in seen:
                continue
            seen.add(job.work_item_id)
            rw = ReworkTask(
                code=f"RW-{db.query(ReworkTask).count() + 1}",
                work_item_id=job.work_item_id,
                line_id=job.line_id,
                session_id=job.session_id,
                round_id=job.round_id,
                component_code=job.component_code,
                component_name=job.component_name,
                station=job.station,
                qty_needed=job.qty_per_plate,
                reason="wait_exceeded",
                status=RW_OPEN,
                created_at=ts,
                note=f"批号 {batch.code} 等待超限需补做",
            )
            db.add(rw)
            db.flush()
            db.add(DisposalTask(
                work_item_id=job.work_item_id,
                session_id=job.session_id,
                reason="component_scrapped",
                status="open",
                created_at=ts,
                note=f"组件 {job.component_code} 等待超限报废 {job.qty_per_plate} 件，补做单 {rw.code}",
                component_code=job.component_code,
                batch_id=batch.id,
            ))
            log_event(db, ts, "component.timeout_scrapped", "system", job.session_id,
                      {"batch": batch.code, "component": job.component_code,
                       "deadline": batch.wait_deadline, "qty": scrap_qty, "rework": rw.code})
    return out


# ---------------- 补做 ----------------

def start_rework(db, rework_id: int, staff, ts: int) -> dict:
    if staff.role != "chef":
        raise DomainError(403, "仅厨师可承接补做")
    rw = db.scalar(select(ReworkTask).where(ReworkTask.id == rework_id).with_for_update())
    if rw is None:
        raise DomainError(404, "补做单不存在")
    if rw.station != staff.station:
        raise DomainError(403, f"补做单 {rw.code} 属 {rw.station} 工位，{staff.name} 不能承接")
    if rw.status == RW_IN_PROGRESS:
        raise DomainError(409, f"补做单 {rw.code} 已在补做中，重复回执不产生新任务")
    if rw.status != RW_OPEN:
        raise DomainError(409, f"补做单 {rw.code} 状态为 {rw.status}")
    down = station_is_down(db, rw.station, ts)
    if down is not None:
        raise DomainError(409, f"{rw.station} 工位停用中（{down.reason}），此刻不能开补做")
    rw.status = RW_IN_PROGRESS
    rw.started_at = ts
    # 派生补做组件任务（与原任务同工艺），标记 rework_task_id；不再额外消耗可售额度（原料已耗）
    rc = db.scalar(select(RecipeComponent).where(
        RecipeComponent.dish_code == _line_dish(db, rw.line_id),
        RecipeComponent.component_code == rw.component_code,
    ))
    job = ComponentJob(
        code=f"CJ-RW{rw.id}-{rw.component_code}",
        work_item_id=rw.work_item_id,
        line_id=rw.line_id,
        session_id=rw.session_id,
        round_id=rw.round_id,
        dish_code=rc.dish_code,
        component_code=rc.component_code,
        component_name=rc.component_name,
        role=rc.role,
        station=rc.station,
        cook_seconds=rc.cook_seconds,
        max_wait_seconds=rc.max_wait_seconds,
        qty_per_plate=rw.qty_needed,
        seq=rc.seq,
        status=JOB_QUEUED,
        rework_task_id=rw.id,
    )
    db.add(job)
    db.flush()
    log_event(db, ts, "rework.started", staff.username, rw.session_id,
              {"rework": rw.code, "job": job.code, "component": rw.component_code})
    return {"rework_code": rw.code, "job_id": job.id, "job_code": job.code,
            "cook_seconds": rc.cook_seconds}


def _line_dish(db, line_id: int) -> str:
    return db.get(OrderLine, line_id).dish_code


def settle_rework_for_batch(db, batch: ComponentBatch, ts: int):
    """补做批号入库后，把对应补做单标记完成。"""
    if batch.origin_rework_id is None:
        return
    rw = db.get(ReworkTask, batch.origin_rework_id)
    if rw is not None and rw.status != RW_DONE:
        rw.status = RW_DONE
        rw.finished_at = ts
        rw.replacement_batch_id = batch.id
        log_event(db, ts, "rework.done", "system", rw.session_id,
                  {"rework": rw.code, "batch": batch.code})


# ---------------- 齐套台与装盘 ----------------

def _available_batches(db, component_code: str, session_id: int, line_id: int) -> list[ComponentBatch]:
    """可领用批号：本订单本行、held、仍有剩余；按做好时刻 FEFO（先做先出）。"""
    rows = db.scalars(
        select(ComponentBatch)
        .where(
            ComponentBatch.component_code == component_code,
            ComponentBatch.session_id == session_id,
            ComponentBatch.line_id == line_id,
            ComponentBatch.status == BATCH_HELD,
            ComponentBatch.remaining_qty > 0,
        )
        .order_by(ComponentBatch.ready_at, ComponentBatch.id)
    ).all()
    return rows


def plating_bench(db, item: WorkItem, ts: int) -> dict:
    """计算一份整菜的齐套情况：余量、欠件、预计等待与装盘资格。"""
    dish_code = _dish_code(db, item)
    recipe = recipe_of(db, dish_code)
    components = []
    plateable = True
    for rc in recipe:
        batches = _available_batches(db, rc.component_code, item.session_id, item.line_id)
        free = sum(b.remaining_qty - b.reserved_qty for b in batches)
        need = rc.qty_per_plate
        have = min(free, need)
        shortage = max(0, need - free)
        if shortage:
            plateable = False
        # 预计等待：欠件时取在制任务最早应做好时刻；否则 0
        eta = None
        if shortage:
            future = db.scalars(
                select(ComponentJob).where(
                    ComponentJob.work_item_id == item.id,
                    ComponentJob.component_code == rc.component_code,
                    ComponentJob.status.in_([JOB_QUEUED, JOB_COOKING]),
                ).order_by(ComponentJob.cook_due_at.asc().nulls_last())
            ).all()
            cooking = [j.cook_due_at for j in future if j.cook_due_at is not None]
            eta = min(cooking) if cooking else None
        # 等待上限校验：最早到期批号
        earliest_deadline = min((b.wait_deadline for b in batches), default=None)
        wait_remaining = (earliest_deadline - ts) if earliest_deadline is not None else None
        components.append({
            "component_code": rc.component_code,
            "component_name": rc.component_name,
            "role": rc.role,
            "station": rc.station,
            "need": need,
            "available_free": free,
            "shortage": shortage,
            "earliest_ready_eta": eta,
            "wait_deadline": earliest_deadline,
            "wait_remaining": wait_remaining,
            "within_wait_limit": wait_remaining is None or wait_remaining >= 0,
            "batches": [
                {"code": b.code, "remaining": b.remaining_qty, "reserved": b.reserved_qty,
                 "ready_at": b.ready_at, "wait_deadline": b.wait_deadline,
                 "origin_rework_id": b.origin_rework_id}
                for b in batches
            ],
        })
    dish = db.get(Dish, _dish_code(db, item))
    return {
        "work_item_id": item.id,
        "work_item_code": item.code,
        "dish_code": dish.code,
        "dish_name": dish.name,
        "plate_seconds": dish.plate_seconds,
        "deadline_seconds": dish.deadline_seconds,
        "plateable": plateable,
        "components": components,
        "now": ts,
    }


def attempt_plating(db, item_id: int, staff, ts: int) -> dict:
    """按菜谱同时领齐主配件装盘。任一件不足则整体不装盘，登记已领/未领，未用须退回复核。"""
    if staff.role not in ("chef", "manager"):
        raise DomainError(403, "仅厨房人员可执行装盘")
    item = db.scalar(select(WorkItem).where(WorkItem.id == item_id).with_for_update())
    if item is None:
        raise DomainError(404, "工作项不存在")
    # 多组件整份在组件制作期间保持 cooking，装盘即其完成步骤；故活动态均可尝试装盘
    if item.status not in ACTIVE_ITEM_STATES:
        raise DomainError(409, f"{item.code} 状态为 {item.status}，不能装盘")
    if item.plating_record_id:
        prev = db.get(PlatingRecord, item.plating_record_id)
        if prev and prev.status == PLATE_SUCCESS:
            raise DomainError(409, f"{item.code} 已完成装盘，不能重复装盘")
    if not is_multi_component(db, _dish_code(db, item)):
        raise DomainError(
            409,
            f"{item.code} 是单组件菜，组件做好即整份待传，无需在齐套台装盘",
        )

    dish_code = _dish_code(db, item)
    recipe = recipe_of(db, dish_code)
    dish = db.get(Dish, dish_code)
    attempt_no = db.query(PlatingRecord).filter(PlatingRecord.work_item_id == item.id).count() + 1

    record = PlatingRecord(
        code=f"PL-{item.code}-{attempt_no}",
        work_item_id=item.id,
        line_id=item.line_id,
        session_id=item.session_id,
        round_id=item.round_id,
        dish_code=dish_code,
        attempt_no=attempt_no,
        status=PLATE_FAILED,
        plate_seconds=dish.plate_seconds,
        started_at=ts,
        acted_by=staff.id,
    )
    db.add(record)
    db.flush()

    # 先锁所有候选批号（按 id 排序避免死锁），再判断齐套
    plan: list[tuple[RecipeComponent, list[tuple[ComponentBatch, int]]]] = []
    all_batch_ids = set()
    shortage_detail = []
    for rc in recipe:
        batches = _available_batches(db, rc.component_code, item.session_id, item.line_id)
        locked = [db.scalar(
            select(ComponentBatch).where(ComponentBatch.id == b.id).with_for_update()
        ) for b in batches]
        locked = [b for b in locked if b.status == BATCH_HELD and (b.remaining_qty - b.reserved_qty) > 0]
        all_batch_ids.update(b.id for b in locked)
        need = rc.qty_per_plate
        alloc = []
        remain = need
        for b in locked:
            take = min(remain, b.remaining_qty - b.reserved_qty)
            if take > 0:
                alloc.append((b, take))
                remain -= take
            if remain == 0:
                break
        if remain > 0:
            shortage_detail.append({
                "component_code": rc.component_code,
                "component_name": rc.component_name,
                "need": need, "shortage": remain,
            })
        plan.append((rc, alloc))

    if shortage_detail:
        # 齐套不足：不消耗任何实物，登记失败与欠件，等待补齐
        record.shortage_detail = json.dumps(shortage_detail, ensure_ascii=False)
        record.note = "齐套不足，未领用任何组件"
        log_event(db, ts, "plating.failed", staff.username, item.session_id,
                  {"record": record.code, "shortage": shortage_detail})
        db.flush()
        return {"status": PLATE_FAILED, "record_code": record.code,
                "plateable": False, "shortage": shortage_detail,
                "used": [], "unused": []}

    # 齐套：逐批号锁定领用（reserved 增加），写领用明细
    used = []
    for rc, alloc in plan:
        for batch, take in alloc:
            batch.reserved_qty += take
            db.add(PlatingUsage(
                plating_record_id=record.id,
                batch_id=batch.id,
                component_code=rc.component_code,
                used_qty=take,
                status=USE_HELD,
            ))
            used.append({"batch": batch.code, "component": rc.component_code, "qty": take})

    # 等待上限复核：任一被领批号已过等待截止，则装盘失败，已领部分进入退回复核流程
    overdue = [
        u for u in db.scalars(select(PlatingUsage).where(
            PlatingUsage.plating_record_id == record.id)).all()
        if db.get(ComponentBatch, u.batch_id).wait_deadline <= ts
    ]
    if overdue:
        record.shortage_detail = json.dumps([
            {"component_code": u.component_code, "reason": "wait_exceeded_at_plating",
             "batch": db.get(ComponentBatch, u.batch_id).code}
            for u in overdue], ensure_ascii=False)
        record.note = "领件后发现组件超过等待上限，装盘失败，已领组件待退回复核"
        log_event(db, ts, "plating.failed", staff.username, item.session_id,
                  {"record": record.code, "reason": "wait_exceeded", "held": len(overdue)})
        db.flush()
        return {"status": PLATE_FAILED, "record_code": record.code,
                "plateable": False, "shortage": json.loads(record.shortage_detail),
                "used": used, "unused": [], "needs_return_review": True}

    # 装盘成功：预留转实际消耗，批号扣减，用尽则 consumed
    finished_at = ts + dish.plate_seconds
    for rc, alloc in plan:
        for batch, take in alloc:
            batch.reserved_qty -= take
            batch.remaining_qty -= take
            if batch.remaining_qty <= 0:
                batch.status = BATCH_CONSUMED
            usage = db.scalar(select(PlatingUsage).where(
                PlatingUsage.plating_record_id == record.id,
                PlatingUsage.batch_id == batch.id,
            ))
            usage.status = USE_CONSUMED
    record.status = PLATE_SUCCESS
    record.finished_at = finished_at
    record.shortage_detail = "[]"
    item.plated_at = finished_at
    item.plating_record_id = record.id
    # 装盘成功 → 整份转为做好待传，并套用齐套/分次放行规则
    from . import domain as _domain
    _domain.mark_item_ready_after_plating(db, item, finished_at)
    log_event(db, ts, "plating.success", staff.username, item.session_id,
              {"record": record.code, "work_item": item.code, "finished_at": finished_at,
               "used": used})
    db.flush()
    return {"status": PLATE_SUCCESS, "record_code": record.code, "plateable": True,
            "finished_at": finished_at, "used": used}


def list_failed_returns(db) -> list[PlatingRecord]:
    """待退回复核的失败装盘（有锁定领用未处理）。"""
    records = db.scalars(
        select(PlatingRecord).where(PlatingRecord.status == PLATE_FAILED)
        .order_by(PlatingRecord.id.desc())
    ).all()
    out = []
    for r in records:
        usages = db.scalars(select(PlatingUsage).where(
            PlatingUsage.plating_record_id == r.id, PlatingUsage.status == USE_HELD
        )).all()
        if usages:
            out.append(r)
    return out


def review_plating_return(db, record_id: int, staff, ts: int) -> dict:
    """经理复核失败装盘：把锁定未用的组件实物退回批号（reserved 减、remaining 回补），登记复核。"""
    if staff.role != "manager":
        raise DomainError(403, "仅值班经理可复核装盘退回")
    record = db.get(PlatingRecord, record_id)
    if record is None:
        raise DomainError(404, "装盘记录不存在")
    if record.status != PLATE_FAILED:
        raise DomainError(409, f"装盘记录 {record.code} 状态为 {record.status}，无需退回复核")
    usages = db.scalars(select(PlatingUsage).where(
        PlatingUsage.plating_record_id == record.id, PlatingUsage.status == USE_HELD
    )).all()
    returned = []
    for u in usages:
        batch = db.scalar(
            select(ComponentBatch).where(ComponentBatch.id == u.batch_id).with_for_update()
        )
        # 领用时仅增加 reserved、未扣减 remaining；复核只释放锁定，不重复回补实物
        batch.reserved_qty -= u.used_qty
        if batch.status in (BATCH_CONSUMED, BATCH_SCRAPPED):
            batch.status = BATCH_HELD
        u.status = USE_RETURNED
        u.returned_qty = u.used_qty
        u.reviewed_by = staff.id
        u.reviewed_at = ts
        returned.append({"batch": batch.code, "component": u.component_code, "qty": u.used_qty})
    record.status = PLATE_REVIEWED
    record.note = (record.note + " | 已退回复核入库").strip(" |")
    log_event(db, ts, "plating.return_reviewed", staff.username, record.session_id,
              {"record": record.code, "returned": returned})
    db.flush()
    return {"record_code": record.code, "returned": returned}


# ---------------- 取消 / 撤行对组件的影响 ----------------

def cancel_jobs_for_item(db, item: WorkItem, ts: int) -> dict:
    """未开做整份取消：未开做组件任务取消；已持有批号不复活、不回库，转处置留痕。"""
    jobs = db.scalars(
        select(ComponentJob).where(ComponentJob.work_item_id == item.id)
    ).all()
    cancelled, held = 0, 0
    for job in jobs:
        if job.status == JOB_QUEUED:
            job.status = JOB_CANCELLED
            cancelled += 1
        elif job.status in (JOB_COOKING, JOB_DONE):
            held += 1
    # 该份名下仍 held 的批号：不退回可售，登记处置去向（已装盘领用的不复活）
    batches = db.scalars(
        select(ComponentBatch).where(
            ComponentBatch.line_id == item.line_id,
            ComponentBatch.session_id == item.session_id,
            ComponentBatch.status == BATCH_HELD,
        )
    ).all()
    for batch in batches:
        if batch.remaining_qty > 0 and batch.reserved_qty == 0:
            db.add(DisposalTask(
                work_item_id=item.id,
                session_id=item.session_id,
                reason="line_cancelled",
                status="open",
                created_at=ts,
                note=f"撤单：组件批号 {batch.code} 余 {batch.remaining_qty} 件不回库，转处置",
                component_code=batch.component_code,
                batch_id=batch.id,
            ))
    return {"cancelled_jobs": cancelled, "in_flight_jobs": held}


def withdraw_item_components(db, item: WorkItem, ts: int):
    """经理撤行：组件任务一律终结，held 批号报废不回库；撤单不产生补做。"""
    jobs = db.scalars(
        select(ComponentJob).where(ComponentJob.work_item_id == item.id)
    ).all()
    for job in jobs:
        if job.status in (JOB_QUEUED, JOB_COOKING, JOB_DONE):
            job.status = JOB_CANCELLED
    batches = db.scalars(
        select(ComponentBatch).where(
            ComponentBatch.line_id == item.line_id,
            ComponentBatch.session_id == item.session_id,
            ComponentBatch.status == BATCH_HELD,
        )
    ).all()
    for batch in batches:
        if batch.reserved_qty > 0:
            continue  # 装盘锁定中的由退回复核收尾，不在撤行里强抹
        if batch.remaining_qty > 0:
            qty = batch.remaining_qty
            batch.status = BATCH_SCRAPPED
            batch.remaining_qty = 0
            batch.scrapped_at = ts
            batch.scrap_reason = "经理撤行，实物不回库"
            db.add(DisposalTask(
                work_item_id=item.id,
                session_id=item.session_id,
                reason="line_cancelled",
                status="open",
                created_at=ts,
                note=f"撤行：组件批号 {batch.code} 报废 {qty} 件，耗用不回库、不补做",
                component_code=batch.component_code,
                batch_id=batch.id,
            ))
            log_event(db, ts, "component.withdrawn_scrap", "manager", item.session_id,
                      {"batch": batch.code, "component": batch.component_code, "qty": qty})


# ---------------- 跨工位时间图 ----------------

def list_plating_targets(db, session_id: int | None, now: int) -> list[dict]:
    """齐套台：列出仍未装盘成功的多组件整份，逐份给出余量/欠件/可装盘资格。

    单组件菜走普通厨房“做好即待传”流程，不进入装盘台。
    """
    q = select(WorkItem).where(WorkItem.status.in_([QUEUED, "cooking", "ready", "serving"]))
    if session_id is not None:
        q = q.where(WorkItem.session_id == session_id)
    items = db.scalars(q.order_by(WorkItem.id)).all()
    out = []
    for it in items:
        if not is_multi_component(db, _dish_code(db, it)):
            continue
        if it.plating_record_id and db.get(PlatingRecord, it.plating_record_id).status == PLATE_SUCCESS:
            continue
        out.append(plating_bench(db, it, now))
    return out


def workshop_timeline(db, session_id: int | None, now: int) -> list[dict]:
    q = select(ComponentJob)
    if session_id is not None:
        q = q.where(ComponentJob.session_id == session_id)
    jobs = db.scalars(q.order_by(ComponentJob.id)).all()
    out = []
    for j in jobs:
        out.append({
            "id": j.id,
            "job_id": j.id,
            "code": j.code,
            "work_item_id": j.work_item_id,
            "work_item_code": db.get(WorkItem, j.work_item_id).code,
            "component": j.component_code,
            "component_code": j.component_code,
            "component_name": j.component_name,
            "role": j.role,
            "station": j.station,
            "status": j.status,
            "started_at": j.started_at,
            "cook_due_at": j.cook_due_at,
            "completed_at": j.completed_at,
            "cook_seconds": j.cook_seconds,
            "max_wait_seconds": j.max_wait_seconds,
            "qty_per_plate": j.qty_per_plate,
            "batch_code": j.batch_id and db.get(ComponentBatch, j.batch_id).code,
            "is_rework": j.rework_task_id is not None,
        })
    return out


def workshop_board(db, station: str | None, now: int) -> dict:
    q = select(ComponentJob)
    if station:
        q = q.where(ComponentJob.station == station)
    jobs = db.scalars(q.order_by(ComponentJob.id)).all()
    groups = {JOB_QUEUED: [], JOB_COOKING: [], JOB_DONE: [], JOB_SCRAPPED: [], JOB_CANCELLED: []}
    for j in jobs:
        groups.setdefault(j.status, []).append(j)
    batches = db.scalars(select(ComponentBatch).order_by(ComponentBatch.id.desc())).all()
    reworks = db.scalars(select(ReworkTask).order_by(ReworkTask.id.desc())).all()
    downtimes = list_downtimes(db)
    return {
        "now": now,
        "station": station,
        "queued": [_job_out(db, j, now) for j in groups[JOB_QUEUED]],
        "cooking": [_job_out(db, j, now) for j in groups[JOB_COOKING]],
        "done": [_job_out(db, j, now) for j in groups[JOB_DONE]],
        "scrapped": [_job_out(db, j, now) for j in groups[JOB_SCRAPPED]],
        "cancelled": [_job_out(db, j, now) for j in groups[JOB_CANCELLED]],
        "batches": [_batch_out(db, b, now) for b in batches],
        "reworks": [_rework_out(db, r) for r in reworks],
        "downtimes": [
            {"id": d.id, "station": d.station, "start_at": d.start_at,
             "end_at": d.end_at, "reason": d.reason, "active": d.start_at <= now < d.end_at}
            for d in downtimes
        ],
    }


def _job_out(db, j: ComponentJob, now: int) -> dict:
    return {
        "id": j.id,
        "code": j.code,
        "work_item_code": db.get(WorkItem, j.work_item_id).code,
        "component_code": j.component_code,
        "component_name": j.component_name,
        "role": j.role,
        "station": j.station,
        "status": j.status,
        "cook_seconds": j.cook_seconds,
        "max_wait_seconds": j.max_wait_seconds,
        "qty_per_plate": j.qty_per_plate,
        "started_at": j.started_at,
        "cook_due_at": j.cook_due_at,
        "completed_at": j.completed_at,
        "batch_id": j.batch_id,
        "rework_task_id": j.rework_task_id,
        "is_rework": j.rework_task_id is not None,
    }


def _batch_out(db, b: ComponentBatch, now: int) -> dict:
    return {
        "id": b.id,
        "code": b.code,
        "component_code": b.component_code,
        "component_name": b.component_name,
        "station": b.station,
        "session_id": b.session_id,
        "line_id": b.line_id,
        "produced_qty": b.produced_qty,
        "remaining_qty": b.remaining_qty,
        "reserved_qty": b.reserved_qty,
        "ready_at": b.ready_at,
        "wait_deadline": b.wait_deadline,
        "wait_remaining": b.wait_deadline - now,
        "status": b.status,
        "scrap_reason": b.scrap_reason,
        "origin_rework_id": b.origin_rework_id,
    }


def _rework_out(db, r: ReworkTask) -> dict:
    return {
        "id": r.id,
        "code": r.code,
        "work_item_id": r.work_item_id,
        "component_code": r.component_code,
        "component_name": r.component_name,
        "station": r.station,
        "qty_needed": r.qty_needed,
        "reason": r.reason,
        "status": r.status,
        "created_at": r.created_at,
        "started_at": r.started_at,
        "finished_at": r.finished_at,
        "note": r.note,
    }
