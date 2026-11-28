from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Column,
    ForeignKey,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.orm import DeclarativeBase, relationship

from .config import settings


class Base(DeclarativeBase):
    pass


class SimClock(Base):
    __tablename__ = "sim_clock"
    id = Column(Integer, primary_key=True)
    now = Column(Integer, nullable=False, default=0)  # 模拟秒，自模拟纪元起


class Dish(Base):
    """虚构菜单。可售份数 = daily_total - reserved - consumed。"""

    __tablename__ = "menu_dishes"

    code = Column(String(16), primary_key=True)
    name = Column(String(64), nullable=False)
    station = Column(String(16), nullable=False)  # HOT/STM/CLD/STD
    cook_seconds = Column(Integer, nullable=False)
    max_wait_seconds = Column(Integer, nullable=False)  # 做好后允许等待，超出转处置
    daily_total = Column(Integer, nullable=False)
    reserved = Column(Integer, nullable=False, default=0)
    consumed = Column(Integer, nullable=False, default=0)
    price = Column(Integer, nullable=False)
    spec_options = Column(Text, nullable=False)  # JSON: {"辣度": [...], "份量": [...]}
    # —— 跨工位装盘工艺（菜谱级）——
    plate_seconds = Column(Integer, nullable=False, default=0)  # 装盘耗时
    deadline_seconds = Column(Integer, nullable=False, default=0)  # 整菜最迟完成相对时长，0=不限
    components = relationship(
        "RecipeComponent", order_by="RecipeComponent.seq", lazy="selectin"
    )


class RecipeComponent(Base):
    """菜谱组件定义：一道菜由若干主件/配件组成，各自有工位、耗时、每份用量、做好后可等时长。"""

    __tablename__ = "recipe_components"
    __table_args__ = (UniqueConstraint("dish_code", "component_code"),)

    id = Column(Integer, primary_key=True)
    dish_code = Column(String(16), ForeignKey("menu_dishes.code"), nullable=False)
    component_code = Column(String(16), nullable=False)  # 如 MP07-MAIN / MP07-SIDE
    component_name = Column(String(64), nullable=False)
    role = Column(String(8), nullable=False)  # main 主件 / side 配件
    station = Column(String(16), nullable=False)  # HOT/STM/CLD
    cook_seconds = Column(Integer, nullable=False)
    qty_per_plate = Column(Integer, nullable=False, default=1)  # 每份整菜需要该组件的数量
    max_wait_seconds = Column(Integer, nullable=False)  # 组件做好后允许等待上限
    seq = Column(Integer, nullable=False, default=1)  # 菜谱内排序


class Staff(Base):
    __tablename__ = "staff"

    id = Column(Integer, primary_key=True)
    username = Column(String(32), unique=True, nullable=False)
    password = Column(String(64), nullable=False)
    name = Column(String(32), nullable=False)
    role = Column(String(16), nullable=False)  # chef / runner / manager
    station = Column(String(16), nullable=True)  # 厨师所属工位


class DiningSession(Base):
    """桌次：标识一次实际用餐，不复用永久桌号。"""

    __tablename__ = "dining_sessions"

    id = Column(Integer, primary_key=True)
    code = Column(String(16), unique=True, nullable=False)  # 稳定桌次号，如 T-1001
    physical_table_no = Column(String(16), nullable=False)  # 物理桌号仅作记录
    status = Column(String(16), nullable=False, default="active")  # active/ended
    next_line_no = Column(Integer, nullable=False, default=1)
    created_at = Column(Integer, nullable=False)
    ended_at = Column(Integer, nullable=True)


class OrderRound(Base):
    """一轮：顾客一次确认生成一轮。"""

    __tablename__ = "order_rounds"
    __table_args__ = (UniqueConstraint("session_id", "round_no"),)

    id = Column(Integer, primary_key=True)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    round_no = Column(Integer, nullable=False)
    dispatch_policy = Column(String(16), nullable=False, default="batch")  # batch/immediate
    status = Column(String(16), nullable=False, default="open")  # open/ended
    created_at = Column(Integer, nullable=False)
    ended_at = Column(Integer, nullable=True)


class OrderLine(Base):
    """点单行：稳定行号 + 菜品/规格快照。"""

    __tablename__ = "order_lines"
    __table_args__ = (UniqueConstraint("session_id", "line_no"),)

    id = Column(Integer, primary_key=True)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    round_id = Column(Integer, ForeignKey("order_rounds.id"), nullable=False)
    line_no = Column(Integer, nullable=False)  # 桌次内稳定编号，撤单后不复用
    dish_code = Column(String(16), nullable=False)
    dish_name_snapshot = Column(String(64), nullable=False)
    spec_snapshot = Column(Text, nullable=False)  # JSON 快照
    spec_text = Column(String(128), nullable=False)
    unit_price = Column(Integer, nullable=False)
    qty = Column(Integer, nullable=False)  # 当前有效份数（改单减少后更新）
    original_qty = Column(Integer, nullable=False)
    remark = Column(String(256), nullable=False, default="")
    status = Column(String(24), nullable=False, default="draft")
    # draft / active / fully_served / cancelled
    created_at = Column(Integer, nullable=False)


class WorkItem(Base):
    """厨房工作项，一份一行；仅顾客确认后生成。"""

    __tablename__ = "work_items"

    id = Column(Integer, primary_key=True)
    code = Column(String(24), unique=True, nullable=False)  # 稳定编号 WI-{line_no}-{seq}
    line_id = Column(Integer, ForeignKey("order_lines.id"), nullable=False)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    round_id = Column(Integer, ForeignKey("order_rounds.id"), nullable=False)
    station = Column(String(16), nullable=False)
    seq = Column(Integer, nullable=False)  # 该行内第几份
    # queued 待开做 / cooking 制作中 / ready 做好待传 / serving 传菜员已接手
    # / served 到桌 / cancelled 未开做退单释放 / disposal 转处置
    status = Column(String(16), nullable=False, default="queued")
    held = Column(Boolean, nullable=False, default=False)  # 齐套策略下暂存
    started_by = Column(Integer, ForeignKey("staff.id"), nullable=True)
    started_at = Column(Integer, nullable=True)
    cook_due_at = Column(Integer, nullable=True)  # 应做好时刻
    ready_at = Column(Integer, nullable=True)
    ready_deadline = Column(Integer, nullable=True)  # ready_at + max_wait
    handed_by = Column(Integer, ForeignKey("staff.id"), nullable=True)
    handed_at = Column(Integer, nullable=True)
    served_by = Column(Integer, ForeignKey("staff.id"), nullable=True)
    served_at = Column(Integer, nullable=True)
    plated_at = Column(Integer, nullable=True)  # 多组件菜：齐套装盘完成时刻
    plating_record_id = Column(Integer, ForeignKey("plating_records.id"), nullable=True)


class ComponentJob(Base):
    """跨工位组件制作任务，一份组件一行；按菜谱从工作项（份）派生。"""

    __tablename__ = "component_jobs"

    id = Column(Integer, primary_key=True)
    code = Column(String(32), unique=True, nullable=False)  # CJ-{work_item_code}-{component_code}
    work_item_id = Column(Integer, ForeignKey("work_items.id"), nullable=False)
    line_id = Column(Integer, ForeignKey("order_lines.id"), nullable=False)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    round_id = Column(Integer, ForeignKey("order_rounds.id"), nullable=False)
    dish_code = Column(String(16), nullable=False)
    component_code = Column(String(16), nullable=False)
    component_name = Column(String(64), nullable=False)
    role = Column(String(8), nullable=False)  # main/side
    station = Column(String(16), nullable=False)
    cook_seconds = Column(Integer, nullable=False)
    max_wait_seconds = Column(Integer, nullable=False)
    qty_per_plate = Column(Integer, nullable=False, default=1)
    seq = Column(Integer, nullable=False, default=1)
    # queued 待开做 / cooking 制作中 / done 已做好入批号 / scrapped 报废 / cancelled 随单取消
    status = Column(String(16), nullable=False, default="queued")
    started_by = Column(Integer, ForeignKey("staff.id"), nullable=True)
    started_at = Column(Integer, nullable=True)
    cook_due_at = Column(Integer, nullable=True)
    completed_at = Column(Integer, nullable=True)
    completed_by = Column(Integer, ForeignKey("staff.id"), nullable=True)
    batch_id = Column(Integer, ForeignKey("component_batches.id"), nullable=True)  # 做好后归属批号
    rework_task_id = Column(Integer, ForeignKey("rework_tasks.id"), nullable=True)  # 非空表示这是补做任务


class ComponentBatch(Base):
    """组件实体批号：本厨房实物，按组件持有剩余数量，带做好时刻与等待截止；不跨订单合锅。"""

    __tablename__ = "component_batches"

    id = Column(Integer, primary_key=True)
    code = Column(String(32), unique=True, nullable=False)  # LOT-{component_code}-{seq}
    component_code = Column(String(16), nullable=False)
    component_name = Column(String(64), nullable=False)
    station = Column(String(16), nullable=False)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)  # 批号只标本厨房实物、绑定本订单
    line_id = Column(Integer, ForeignKey("order_lines.id"), nullable=False)
    produced_qty = Column(Integer, nullable=False, default=0)  # 入库数量
    remaining_qty = Column(Integer, nullable=False, default=0)  # 剩余可领用数量
    reserved_qty = Column(Integer, nullable=False, default=0)  # 装盘尝试中锁定（失败即释放或转退回）
    ready_at = Column(Integer, nullable=False)
    wait_deadline = Column(Integer, nullable=False)  # ready_at + 组件 max_wait
    # held 齐套暂存(可领用) / consumed 用尽 / scrapped 报废 / returned 已退回复核入库
    status = Column(String(16), nullable=False, default="held")
    scrapped_at = Column(Integer, nullable=True)
    scrap_reason = Column(String(256), nullable=False, default="")
    origin_rework_id = Column(Integer, ForeignKey("rework_tasks.id"), nullable=True)  # 补做产出的批号


class PlatingRecord(Base):
    """一次装盘尝试：必须同时领齐主配件；登记实际已用与未用，失败不抹掉实物消耗。"""

    __tablename__ = "plating_records"

    id = Column(Integer, primary_key=True)
    code = Column(String(32), unique=True, nullable=False)  # PL-{work_item_code}
    work_item_id = Column(Integer, ForeignKey("work_items.id"), nullable=False)
    line_id = Column(Integer, ForeignKey("order_lines.id"), nullable=False)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    round_id = Column(Integer, ForeignKey("order_rounds.id"), nullable=False)
    dish_code = Column(String(16), nullable=False)
    attempt_no = Column(Integer, nullable=False, default=1)
    # failed 齐套不足/部分领用待复核 / reviewed 未用已退回复核 / success 装盘成功
    status = Column(String(16), nullable=False, default="failed")
    plate_seconds = Column(Integer, nullable=False, default=0)
    started_at = Column(Integer, nullable=False)
    finished_at = Column(Integer, nullable=True)  # 成功装盘完成时刻
    shortage_detail = Column(Text, nullable=False, default="[]")  # JSON 欠件清单
    note = Column(String(256), nullable=False, default="")
    acted_by = Column(Integer, ForeignKey("staff.id"), nullable=True)


class PlatingUsage(Base):
    """装盘领用/退回明细：哪个批号被领了几件、是否已退回复核。一件不能进两盘。"""

    __tablename__ = "plating_usages"

    id = Column(Integer, primary_key=True)
    plating_record_id = Column(Integer, ForeignKey("plating_records.id"), nullable=False)
    batch_id = Column(Integer, ForeignKey("component_batches.id"), nullable=False)
    component_code = Column(String(16), nullable=False)
    used_qty = Column(Integer, nullable=False, default=0)  # 本次实际领用
    # held 锁定中 / consumed 已随成功装盘消耗 / returned 未用退回复核
    status = Column(String(16), nullable=False, default="held")
    returned_qty = Column(Integer, nullable=False, default=0)
    reviewed_by = Column(Integer, ForeignKey("staff.id"), nullable=True)
    reviewed_at = Column(Integer, nullable=True)


class ReworkTask(Base):
    """补做待办：组件报废后生成，标明补哪个组件、几件、为何补；耗掉的原料不返库存。"""

    __tablename__ = "rework_tasks"

    id = Column(Integer, primary_key=True)
    code = Column(String(32), unique=True, nullable=False)  # RW-{seq}
    work_item_id = Column(Integer, ForeignKey("work_items.id"), nullable=False)
    line_id = Column(Integer, ForeignKey("order_lines.id"), nullable=False)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    round_id = Column(Integer, ForeignKey("order_rounds.id"), nullable=False)
    component_code = Column(String(16), nullable=False)
    component_name = Column(String(64), nullable=False)
    station = Column(String(16), nullable=False)
    qty_needed = Column(Integer, nullable=False)
    reason = Column(String(64), nullable=False)  # scrapped / wait_exceeded
    # open 待补做 / in_progress 补做中 / done 已补做入库
    status = Column(String(16), nullable=False, default="open")
    created_at = Column(Integer, nullable=False)
    started_at = Column(Integer, nullable=True)
    finished_at = Column(Integer, nullable=True)
    replacement_batch_id = Column(Integer, ForeignKey("component_batches.id"), nullable=True)
    note = Column(String(256), nullable=False, default="")


class StationDowntime(Base):
    """工位临时停用区间：停用期间该工位不能开做新组件，用于演示倒排受停用影响。"""

    __tablename__ = "station_downtimes"

    id = Column(Integer, primary_key=True)
    station = Column(String(16), nullable=False)
    start_at = Column(Integer, nullable=False)
    end_at = Column(Integer, nullable=False)
    reason = Column(String(256), nullable=False, default="")
    created_by = Column(Integer, ForeignKey("staff.id"), nullable=True)
    created_at = Column(Integer, nullable=False)


class DisposalTask(Base):
    """处置事项：开做后撤单 / 等待超限 / 组件报废。耗用数不退回可售。"""

    __tablename__ = "disposal_tasks"

    id = Column(Integer, primary_key=True)
    work_item_id = Column(Integer, ForeignKey("work_items.id"), nullable=False)
    session_id = Column(Integer, ForeignKey("dining_sessions.id"), nullable=False)
    reason = Column(String(32), nullable=False)  # line_cancelled / wait_exceeded / component_scrapped
    status = Column(String(16), nullable=False, default="open")  # open/confirmed
    created_at = Column(Integer, nullable=False)
    confirmed_at = Column(Integer, nullable=True)
    confirmed_by = Column(Integer, ForeignKey("staff.id"), nullable=True)
    note = Column(String(256), nullable=False, default="")
    component_code = Column(String(16), nullable=True)  # 组件级报废时记录
    batch_id = Column(Integer, ForeignKey("component_batches.id"), nullable=True)


class EventLog(Base):
    __tablename__ = "event_log"

    id = Column(Integer, primary_key=True)
    ts = Column(Integer, nullable=False)
    session_id = Column(Integer, nullable=True)
    kind = Column(String(48), nullable=False)
    actor = Column(String(64), nullable=False, default="system")
    payload = Column(Text, nullable=False, default="{}")


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_records"
    __table_args__ = (PrimaryKeyConstraint("key", "scope"),)

    key = Column(String(96), nullable=False)
    scope = Column(String(64), nullable=False)  # staff id 或 customer:session:x
    status_code = Column(Integer, nullable=False)
    body = Column(Text, nullable=False)
    created_at = Column(Integer, nullable=False)


def build_engine():
    return create_engine(
        settings.database_url,
        pool_size=10,
        max_overflow=20,
        connect_args={"options": "-c statement_timeout=5000"},
    )


engine = build_engine()
