from __future__ import annotations

from installer.context import InstallerContext, InstallProfile
from installer.steps.credentials import CredentialsStep


class TestCredentialsStep:
    def test_configure_revolut_x_credentials_when_enabled(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        context = InstallerContext(
            project_root=tmp_path,
            venv_dir=tmp_path / "venv",
            profile=InstallProfile.CUSTOM,
            interactive=True,
        )
        confirms = iter([False, False, True, False, False])
        texts = iter(["revx-api-key", "/keys/revolut.pem", "EEA"])
        monkeypatch.setattr(
            "installer.steps.credentials.prompt_confirm",
            lambda _label, default=False: next(confirms),
        )
        monkeypatch.setattr(
            "installer.steps.credentials.prompt_text",
            lambda _label, default=None, validator=None: next(texts),
        )
        monkeypatch.setattr(
            "installer.steps.credentials.prompt_password",
            lambda _label, default=None: "",
        )

        step = CredentialsStep()
        assert step.run(context) is True
        assert context.credentials.revolut_x_key == "revx-api-key"
        assert context.credentials.revolut_x_secret_key_path == "/keys/revolut.pem"
        assert context.credentials.revolut_x_region == "EEA"

    def test_skip_revolut_x_credentials_when_declined(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        context = InstallerContext(
            project_root=tmp_path,
            venv_dir=tmp_path / "venv",
            profile=InstallProfile.CUSTOM,
            interactive=True,
        )
        confirms = iter([False, False, False, False, False])
        monkeypatch.setattr(
            "installer.steps.credentials.prompt_confirm",
            lambda _label, default=False: next(confirms),
        )

        step = CredentialsStep()
        assert step.run(context) is True
        assert context.credentials.revolut_x_key == ""
        assert context.credentials.revolut_x_secret_key_path == ""
        assert context.credentials.revolut_x_region == ""

    def test_configure_robinhood_crypto_credentials_when_enabled(
        self,
        tmp_path,
        monkeypatch,
    ) -> None:
        context = InstallerContext(
            project_root=tmp_path,
            venv_dir=tmp_path / "venv",
            profile=InstallProfile.CUSTOM,
            interactive=True,
        )
        confirms = iter([False, False, False, True, False])
        texts = iter(["rh-api-key", "/keys/robinhood.pem"])
        monkeypatch.setattr(
            "installer.steps.credentials.prompt_confirm",
            lambda _label, default=False: next(confirms),
        )
        monkeypatch.setattr(
            "installer.steps.credentials.prompt_text",
            lambda _label, default=None, validator=None: next(texts),
        )

        step = CredentialsStep()
        assert step.run(context) is True
        assert context.credentials.robinhood_crypto_key == "rh-api-key"
        assert context.credentials.robinhood_crypto_secret_key_path == "/keys/robinhood.pem"
