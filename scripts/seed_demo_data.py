from __future__ import annotations

import argparse

from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager
from src.server.services.demo_data_seeder import DemoDataSeeder
from src.vcs.application.service import VCSService


class DemoSeedCli:
    """Standalone CLI entrypoint for idempotently seeding demo research data."""

    @staticmethod
    def parse_args() -> argparse.Namespace:
        parser = argparse.ArgumentParser(
            description="Seed deterministic demo research, backtest, and drift data."
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Overwrite existing demo seed records for BTC_USD and SOL_USD.",
        )
        parser.add_argument(
            "--seed",
            type=int,
            default=42,
            help="Random seed for deterministic synthetic market data generation.",
        )
        return parser.parse_args()

    def run(self) -> None:
        args = self.parse_args()
        db_manager = SqlAlchemyDatabaseManager()
        db_manager.initialize()
        vcs_service = VCSService(db_manager)
        seeder = DemoDataSeeder(
            db_manager=db_manager,
            vcs_service=vcs_service,
            seed=args.seed,
        )
        summary = seeder.seed_if_needed(force=args.force)
        print(
            f"Demo seed complete | seeded={summary.seeded_assets} "
            f"| skipped={summary.skipped_assets}"
        )


if __name__ == "__main__":
    DemoSeedCli().run()
