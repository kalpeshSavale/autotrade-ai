"""One place to import every repository from."""

from dataclasses import dataclass

from pymongo.database import Database

from autotrade.db.repo_market import CandleRepository, SignalRepository
from autotrade.db.repo_system import AuditLogRepository, SystemStateRepository
from autotrade.db.repo_trading import (
    DailySummaryRepository,
    PaperOrderRepository,
    PaperTradeRepository,
    PositionRepository,
)


@dataclass(frozen=True)
class Repositories:
    candles: CandleRepository
    signals: SignalRepository
    paper_orders: PaperOrderRepository
    paper_trades: PaperTradeRepository
    positions: PositionRepository
    daily_summary: DailySummaryRepository
    audit_log: AuditLogRepository
    system_state: SystemStateRepository

    @classmethod
    def from_db(cls, db: Database) -> "Repositories":
        return cls(
            candles=CandleRepository(db),
            signals=SignalRepository(db),
            paper_orders=PaperOrderRepository(db),
            paper_trades=PaperTradeRepository(db),
            positions=PositionRepository(db),
            daily_summary=DailySummaryRepository(db),
            audit_log=AuditLogRepository(db),
            system_state=SystemStateRepository(db),
        )
