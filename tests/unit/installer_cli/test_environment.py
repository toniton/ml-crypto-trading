from cryptography.fernet import Fernet

from installer.context import InstallerContext
from installer.steps.environment import EnvironmentStep
from src.security.credential_cipher import CredentialCipher


def test_environment_step_name():
    step = EnvironmentStep()
    assert step.name == "Environment File (.env) Configuration"


def test_environment_step_creates_env_if_missing(tmp_path):
    context = InstallerContext(
        project_root=tmp_path,
        venv_dir=tmp_path / "venv",
        interactive=False,
    )
    step = EnvironmentStep()
    step.run(context)
    assert (tmp_path / ".env").exists()


def test_environment_step_creates_backup_when_env_exists(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("OLD_KEY=old_value\n", encoding="utf-8")
    context = InstallerContext(
        project_root=tmp_path,
        venv_dir=tmp_path / "venv",
        interactive=False,
    )
    step = EnvironmentStep()
    step.run(context)
    backups = list(tmp_path.glob(".env.backup.*"))
    assert len(backups) == 1


def test_environment_step_updates_existing_key(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("APP_ENV=old_value\n", encoding="utf-8")
    context = InstallerContext(
        project_root=tmp_path,
        venv_dir=tmp_path / "venv",
        interactive=False,
    )
    context.app.app_env = "staging"
    step = EnvironmentStep()
    step.run(context)
    assert "APP_ENV=staging" in env_file.read_text(encoding="utf-8")


def test_environment_step_appends_new_key(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("EXISTING=1\n", encoding="utf-8")
    context = InstallerContext(
        project_root=tmp_path,
        venv_dir=tmp_path / "venv",
        interactive=False,
    )
    context.credentials.crypto_dot_com_key = "test_key_123"
    step = EnvironmentStep()
    step.run(context)
    assert "CRYPTO_DOT_COM__API_KEY=test_key_123" in env_file.read_text(encoding="utf-8")


def test_environment_step_dry_run_leaves_file_untouched(tmp_path):
    context = InstallerContext(
        project_root=tmp_path,
        venv_dir=tmp_path / "venv",
        dry_run=True,
        interactive=False,
    )
    step = EnvironmentStep()
    step.run(context)
    assert not (tmp_path / ".env").exists()


def test_environment_step_handles_backslashes_in_secrets(tmp_path):
    env_file = tmp_path / ".env"
    env_file.write_text("CRYPTO_DOT_COM__SECRET_KEY=placeholder\n", encoding="utf-8")
    context = InstallerContext(
        project_root=tmp_path,
        venv_dir=tmp_path / "venv",
        interactive=False,
    )
    context.credentials.crypto_dot_com_secret = r"secret\1\g<test>"
    step = EnvironmentStep()
    step.run(context)
    assert r"CRYPTO_DOT_COM__SECRET_KEY=secret\1\g<test>" in env_file.read_text(encoding="utf-8")


def test_environment_step_fresh_run_uses_context_password_not_example(tmp_path):
    example_file = tmp_path / ".env.example"
    example_file.write_text("POSTGRES_PASSWORD=your_password_here\n", encoding="utf-8")
    context = InstallerContext(
        project_root=tmp_path,
        venv_dir=tmp_path / "venv",
        interactive=False,
    )
    step = EnvironmentStep()
    step.run(context)
    env_content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "POSTGRES_PASSWORD=postgres" in env_content


def test_environment_step_generates_valid_credential_encryption_key_when_missing(tmp_path):
    context = InstallerContext(
        project_root=tmp_path,
        venv_dir=tmp_path / "venv",
        interactive=False,
    )
    step = EnvironmentStep()
    step.run(context)

    env_lines = (tmp_path / ".env").read_text(encoding="utf-8").splitlines()
    key_lines = [line for line in env_lines if line.startswith("CREDENTIAL_ENCRYPTION_KEY=")]
    assert len(key_lines) == 1
    generated_key = key_lines[0].split("=", 1)[1]
    assert len(generated_key) > 0
    Fernet(generated_key.encode("utf-8"))

    cipher = CredentialCipher(generated_key)
    encrypted = cipher.encrypt("revx-secret")
    assert cipher.decrypt(encrypted) == "revx-secret"


def test_environment_step_preserves_existing_credential_encryption_key(tmp_path):
    existing_key = Fernet.generate_key().decode("utf-8")
    env_file = tmp_path / ".env"
    env_file.write_text(
        f"CREDENTIAL_ENCRYPTION_KEY={existing_key}\n",
        encoding="utf-8",
    )
    context = InstallerContext(
        project_root=tmp_path,
        venv_dir=tmp_path / "venv",
        interactive=False,
    )
    step = EnvironmentStep()
    step.run(context)

    env_content = env_file.read_text(encoding="utf-8")
    assert f"CREDENTIAL_ENCRYPTION_KEY={existing_key}" in env_content


def test_environment_step_writes_revolut_x_variables_when_configured(tmp_path):
    context = InstallerContext(
        project_root=tmp_path,
        venv_dir=tmp_path / "venv",
        interactive=False,
    )
    context.credentials.revolut_x_key = "revx-key-123"
    context.credentials.revolut_x_secret_key_path = "/tmp/revx_private.pem"
    context.credentials.revolut_x_region = "EEA"

    step = EnvironmentStep()
    step.run(context)

    env_content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "REVOLUT_X__API_KEY=revx-key-123" in env_content
    assert "REVOLUT_X__SECRET_KEY_PATH=/tmp/revx_private.pem" in env_content
    assert "REVOLUT_X__REGION=EEA" in env_content


def test_environment_step_omits_revolut_x_variables_when_empty(tmp_path):
    context = InstallerContext(
        project_root=tmp_path,
        venv_dir=tmp_path / "venv",
        interactive=False,
    )
    step = EnvironmentStep()
    step.run(context)

    env_content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "REVOLUT_X__API_KEY=" not in env_content
    assert "REVOLUT_X__SECRET_KEY_PATH=" not in env_content
    assert "REVOLUT_X__REGION=" not in env_content


def test_environment_step_writes_robinhood_crypto_variables_when_configured(tmp_path):
    context = InstallerContext(
        project_root=tmp_path,
        venv_dir=tmp_path / "venv",
        interactive=False,
    )
    context.credentials.robinhood_crypto_key = "rh-key-123"
    context.credentials.robinhood_crypto_secret_key_path = "/tmp/rh_private.pem"

    step = EnvironmentStep()
    step.run(context)

    env_content = (tmp_path / ".env").read_text(encoding="utf-8")
    assert "ROBINHOOD_CRYPTO__API_KEY=rh-key-123" in env_content
    assert "ROBINHOOD_CRYPTO__SECRET_KEY_PATH=/tmp/rh_private.pem" in env_content
