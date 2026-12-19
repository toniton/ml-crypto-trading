"""Environment file (.env) generation and synchronization step."""

import base64
from datetime import datetime
from pathlib import Path
import re
import secrets
import shutil
from typing import Dict

from installer.context import DatabaseMode, InstallerContext
from installer.steps.base import BaseStep
from installer.ui.console import console


class EnvironmentStep(BaseStep):
    """Writes environment configuration to .env safely with backup."""

    @property
    def name(self) -> str:
        return "Environment File (.env) Configuration"

    def run(self, context: InstallerContext) -> bool:
        console.print_section(self.name)

        env_path = context.env_file_path
        example_path = context.env_example_path
        is_pre_existing = env_path.exists()

        if context.dry_run:
            console.info(f"[dry-run] Would generate and write configuration to {env_path}")
            return True

        if is_pre_existing:
            backup_path = self._create_backup(env_path)
            console.info(f"Backed up existing .env to {backup_path.name}")
        elif example_path.exists():
            shutil.copy(example_path, env_path)
            console.info(f"Initialized .env from {example_path.name}")
        else:
            env_path.touch()
            console.info("Created new empty .env file")

        variables = self._build_variable_map(context, is_pre_existing=is_pre_existing)
        self._apply_variables(env_path, variables)
        console.success(f"Updated {env_path.name} with configuration settings.")
        return True

    def _create_backup(self, env_path: Path) -> Path:
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = env_path.parent / f".env.backup.{timestamp}"
        shutil.copy(env_path, backup_path)
        return backup_path

    def _read_existing_env(self, env_path: Path) -> Dict[str, str]:
        if not env_path.exists():
            return {}
        result: Dict[str, str] = {}
        for line in env_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, val = line.split("=", 1)
                result[key.strip()] = val.strip()
        return result

    @staticmethod
    def _generate_encryption_key() -> str:
        return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("utf-8")

    def _build_variable_map(self, context: InstallerContext, is_pre_existing: bool = True) -> Dict[str, str]:
        existing = self._read_existing_env(context.env_file_path) if is_pre_existing else {}

        var_map: Dict[str, str] = {
            "APP_ENV": context.app.app_env,
            "LOG_LEVEL": context.app.log_level,
            "TENANT_USER_ID": context.app.tenant_user_id,
        }

        if not existing.get("CREDENTIAL_ENCRYPTION_KEY", "").strip():
            var_map["CREDENTIAL_ENCRYPTION_KEY"] = self._generate_encryption_key()

        if context.database.mode != DatabaseMode.SKIP:
            host_val = context.database.host_with_port
            user_val = context.database.user
            pass_val = context.database.password
            db_val = context.database.name

            if not context.interactive and existing:
                host_val = existing.get("DATABASE_CONNECTION_HOST", host_val)
                user_val = existing.get("POSTGRES_USER", user_val)
                pass_val = existing.get("POSTGRES_PASSWORD", pass_val)
                db_val = existing.get("POSTGRES_DATABASE", db_val)

            var_map["DATABASE_CONNECTION_HOST"] = host_val
            var_map["POSTGRES_USER"] = user_val
            var_map["POSTGRES_PASSWORD"] = pass_val
            var_map["POSTGRES_DATABASE"] = db_val

        creds = context.credentials
        credential_env_pairs = (
            ("CRYPTO_DOT_COM__API_KEY", creds.crypto_dot_com_key),
            ("CRYPTO_DOT_COM__SECRET_KEY", creds.crypto_dot_com_secret),
            ("CCXT_PROVIDERS__BINANCE__API_KEY", creds.binance_key),
            ("CCXT_PROVIDERS__BINANCE__SECRET_KEY", creds.binance_secret),
            ("REVOLUT_X__API_KEY", creds.revolut_x_key),
            ("REVOLUT_X__SECRET_KEY_PATH", creds.revolut_x_secret_key_path),
            ("REVOLUT_X__REGION", creds.revolut_x_region),
            ("ROBINHOOD_CRYPTO__API_KEY", creds.robinhood_crypto_key),
            ("ROBINHOOD_CRYPTO__SECRET_KEY_PATH", creds.robinhood_crypto_secret_key_path),
            ("LLM_PROVIDER__DEEPSEEK__API_KEY", creds.deepseek_key),
            ("LLM_PROVIDER__GEMINI__API_KEY", creds.gemini_key),
            ("LLM_PROVIDER__GROQ__API_KEY", creds.groq_key),
        )
        for env_key, env_value in credential_env_pairs:
            if env_value:
                var_map[env_key] = env_value

        return var_map

    def _apply_variables(self, env_path: Path, variables: Dict[str, str]) -> None:
        content = env_path.read_text(encoding="utf-8") if env_path.exists() else ""

        for key, val in variables.items():
            pattern = rf"^{re.escape(key)}=.*$"
            replacement = f"{key}={val}"
            if re.search(pattern, content, flags=re.MULTILINE):
                content = re.sub(pattern, lambda _, r=replacement: r, content, flags=re.MULTILINE)
            else:
                content = content.rstrip() + f"\n{replacement}\n"

        env_path.write_text(content, encoding="utf-8")
