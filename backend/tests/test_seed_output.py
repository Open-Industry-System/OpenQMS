from app import seed as seed_module

DEFAULT_PASSWORDS = (
    "Admin@2026",
    "Engineer@2026",
    "Manager@2026",
    "Viewer@2026",
    "GroupAdmin@2026",
)


def test_production_seed_summary_omits_all_credentials(capsys):
    seed_module.print_seed_summary(print_credentials=False)
    output = capsys.readouterr()
    combined = output.out + output.err
    assert "Seed data created successfully!" in combined
    for password in DEFAULT_PASSWORDS:
        assert password not in combined


def test_development_seed_summary_has_no_public_admin_credentials(capsys):
    seed_module.print_seed_summary(print_credentials=True)
    output = capsys.readouterr().out
    assert "Admin@2026" not in output
    assert "GroupAdmin@2026" not in output
    assert "bootstrap_admin" in output


def test_parse_args_no_print_credentials():
    args = seed_module.parse_args(["--no-print-credentials"])
    assert args.no_print_credentials is True


def test_parse_args_defaults_to_print_credentials():
    args = seed_module.parse_args([])
    assert args.no_print_credentials is False


def test_default_seed_business_identities_are_private_and_disabled(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "DEMO_ACCOUNT_MODE", "disabled")
    generated = []
    monkeypatch.setattr(seed_module, "hash_password", lambda value: generated.append(value) or "hash")
    for username, role in (("engineer", "field_qe"), ("manager", "manager"), ("viewer", "viewer")):
        account = seed_module._business_user(username, username, role, {role: None})
        assert account.is_active is False
        assert account.password_hash == "hash"
    assert len(set(generated)) == 3
    assert all(len(value) >= 32 and value not in DEFAULT_PASSWORDS for value in generated)


def test_demo_account_mode_is_limited_to_expected_identity_and_role(monkeypatch):
    from app.config import settings
    from app.core.security import DEMO_IDENTITIES, demo_password

    monkeypatch.setattr(settings, "TENANT_MODE", "single")
    for mode, expected in (
        ("disabled", set()),
        ("viewer", {"viewer"}),
        ("public", {"viewer", "engineer", "manager"}),
        ("preview", {"viewer", "demo-engineer", "demo-manager"}),
    ):
        monkeypatch.setattr(settings, "DEMO_ACCOUNT_MODE", mode)
        assert {name for name, (role, _) in DEMO_IDENTITIES.items() if demo_password(name, role)} == expected
        assert demo_password("manager", "admin") is None
        assert demo_password("viewer", "manager") is None
    monkeypatch.setattr(settings, "TENANT_MODE", "production")
    assert demo_password("viewer", "viewer") is None


def test_legacy_preview_needs_isolated_database_and_readonly_initializer(monkeypatch):
    from pathlib import Path

    from app.config import Settings

    mount = "/run/openqms-preview-initialize.py"
    database = "postgresql+asyncpg://qms:fixture@db/qms_preview"
    relay = "http://model-relay:18564/v1"
    monkeypatch.delenv("DEMO_ACCOUNT_MODE", raising=False)
    monkeypatch.delenv("AI_RELAY_ONLY", raising=False)

    def config(**changes):
        values = dict(DATABASE_URL=database, TENANT_MODE="single", OPENQMS_PROFILE="standard",
                      LLM_BASE_URL=relay, EMBEDDING_BASE_URL=relay, SECRET_KEY="fixture-only")
        return Settings(_env_file=None, **(values | changes))

    mounts = ""
    original = Path.read_text

    def read_mounts(path, *args, **kwargs):
        if path == Path("/proc/self/mountinfo"):
            return mounts
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", read_mounts)
    assert config().DEMO_ACCOUNT_MODE == "disabled"
    mounts = f"1 2 0:1 /init {mount} rw,relatime - ext4 /dev/vda rw"
    assert config().DEMO_ACCOUNT_MODE == "disabled"
    mounts = mounts.replace("rw,relatime", "ro,relatime")
    assert config().DEMO_ACCOUNT_MODE == "preview"
    assert config().AI_RELAY_ONLY
    assert not config(LLM_BASE_URL="https://example.org").AI_RELAY_ONLY
    assert not config(AI_RELAY_ONLY=False).AI_RELAY_ONLY
    for changes in (
        {"DEMO_ACCOUNT_MODE": "disabled"}, {"OPENQMS_PROFILE": "production"},
        {"TENANT_MODE": "production"}, {"DATABASE_URL": database + "_other"},
        {"DATABASE_URL": database.replace("@db/", "@elsewhere/")},
    ):
        assert config(**changes).DEMO_ACCOUNT_MODE == "disabled"
