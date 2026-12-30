from __future__ import annotations

import argparse
import os
from contextlib import nullcontext

from dotenv import load_dotenv

from src.configuration.llm_config import LlmConfig
from src.database.sqlalchemy_database_manager import SqlAlchemyDatabaseManager
from src.database.tenant_context import TenantContext
from src.security.credential_cipher import CredentialCipher
from src.security.secret_resolver import CloudSecretResolver
from src.server.services.demo_data_seeder import DemoDataSeeder, DemoSeedOptions
from src.vcs.application.service import VCSService


class DemoSeedCli:
    """Standalone CLI entrypoint for deterministic demo seeding with cloud secrets."""

    @staticmethod
    def parse_args() -> argparse.Namespace:
        parser = argparse.ArgumentParser(
            description=(
                "Seed deterministic demo VCS config, exchanges, Gemini AI model, "
                "and research/scorecard data."
            )
        )
        parser.add_argument(
            "--force",
            action="store_true",
            help="Overwrite existing demo seed artifacts for BTC_USD and SOL_USD.",
        )
        parser.add_argument(
            "--seed",
            type=int,
            default=42,
            help="Random seed for deterministic synthetic market data generation.",
        )
        parser.add_argument(
            "--secret-provider",
            default=os.getenv("SECRET_PROVIDER", "auto"),
            choices=("auto", "gcp", "aws_ssm", "env"),
            help="Cloud secret backend used to resolve Gemini and exchange credentials.",
        )
        parser.add_argument(
            "--gcp-project-id",
            "--gcp-project",
            dest="gcp_project_id",
            default=os.getenv("GCP_PROJECT_ID") or os.getenv("GOOGLE_CLOUD_PROJECT"),
            help="GCP project ID for Secret Manager lookup.",
        )
        parser.add_argument(
            "--demo-llm-model-id",
            "--gemini-model",
            dest="demo_llm_model_id",
            default=os.getenv(
                "DEMO_LLM_MODEL_ID", DemoDataSeeder.DEFAULT_GEMINI_MODEL_ID
            ),
            help="Gemini model ID from llm.yaml to activate for the demo account.",
        )
        parser.add_argument(
            "--tenant-id",
            default=None,
            help="Optional TENANT_USER_ID scope for tenant-isolated seeding.",
        )
        return parser.parse_args()

    def run(self) -> None:
        load_dotenv(override=False)
        args = self.parse_args()
        db_manager = SqlAlchemyDatabaseManager()
        db_manager.initialize()
        vcs_service = VCSService(db_manager)
        llm_config = LlmConfig()
        cipher = CredentialCipher(os.getenv("CREDENTIAL_ENCRYPTION_KEY"))
        resolver = CloudSecretResolver(
            secret_provider=args.secret_provider,
            tenant_user_id=args.tenant_id,
            gcp_project_id=args.gcp_project_id,
        )
        seeder = DemoDataSeeder(
            db_manager=db_manager,
            vcs_service=vcs_service,
            secret_resolver=resolver,
            llm_config=llm_config,
            options=DemoSeedOptions(
                credential_cipher=cipher,
                gemini_model_id=args.demo_llm_model_id,
                seed=args.seed,
                tenant_user_id=args.tenant_id,
            ),
        )
        scope_ctx = (
            TenantContext.scope(args.tenant_id) if args.tenant_id else nullcontext()
        )
        with scope_ctx:
            summary = seeder.seed_if_needed(force=args.force)
        print(
            f"Demo seed complete | version={summary.seed_version} "
            f"| seeded={summary.seeded_assets} | skipped={summary.skipped_assets} "
            f"| exchanges={summary.configured_exchanges} "
            f"| llm={summary.active_llm_model_id} "
            f"| llm_source={summary.llm_credential_source}"
        )


if __name__ == "__main__":
    DemoSeedCli().run()
