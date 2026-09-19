import tomllib

import httpx

from hearth import cli, config, doctor


def _cfg(**sources):
    cfg = config.parse(tomllib.loads(config.DEFAULT_CONFIG))
    for name, enabled in sources.items():
        cfg.sources[name].enabled = enabled
    return cfg


def _client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_ollama_with_model_pulled():
    client = _client(lambda req: httpx.Response(
        200, json={"models": [{"name": "qwen3:4b"}, {"name": "llama3:latest"}]}))
    status = {c.name: c.status for c in doctor.check_ollama(_cfg(), client)}
    assert status == {"Ollama": doctor.OK, "Local model": doctor.OK}


def test_ollama_model_missing_suggests_pull():
    client = _client(lambda req: httpx.Response(200, json={"models": []}))
    model = doctor.check_ollama(_cfg(), client)[1]
    assert model.status == doctor.FAIL and "ollama pull qwen3:4b" in model.fix


def test_ollama_unreachable():
    def refuse(req):
        raise httpx.ConnectError("refused")
    [check] = doctor.check_ollama(_cfg(), _client(refuse))
    assert check.status == doctor.FAIL and "not reachable" in check.detail


def test_fda_granted(hearth_home):
    (hearth_home / doctor.FDA_PROBE).mkdir(parents=True)
    assert doctor.check_full_disk_access(_cfg(imessage=True)).status == doctor.OK


def test_fda_missing_only_fails_when_needed(hearth_home):
    probe = hearth_home / doctor.FDA_PROBE
    probe.mkdir(parents=True)
    probe.chmod(0)
    try:
        assert doctor.check_full_disk_access(_cfg()).status == doctor.OK
        check = doctor.check_full_disk_access(_cfg(imessage=True, notes=True))
        assert check.status == doctor.FAIL
        assert "notes, imessage" in check.detail
        assert "never changes this" in check.fix
    finally:
        probe.chmod(0o700)


def test_disk_check_warns_when_low(monkeypatch, hearth_home):
    monkeypatch.setattr(doctor.shutil, "disk_usage",
                        lambda p: type("U", (), {"free": 1e9})())
    assert doctor.check_disk().status == doctor.WARN


def test_data_dir_permissions(hearth_home):
    assert doctor.check_data_dir().status == doctor.FAIL
    config.write_default()
    assert doctor.check_data_dir().status == doctor.OK
    (hearth_home / ".hearth").chmod(0o755)
    assert doctor.check_data_dir().status == doctor.WARN


def test_bad_config_stops_doctor(hearth_home):
    path, _ = config.write_default()
    path.write_text('[llm.cloud]\nprovider = "nope"\n')
    checks = doctor.run_all()
    assert checks[-1].name == "Config" and checks[-1].status == doctor.FAIL


def test_cli_init_then_doctor(hearth_home, capsys, monkeypatch):
    assert cli.main(["init"]) == 0
    assert (hearth_home / ".hearth" / "state.db").exists()
    assert "Created" in capsys.readouterr().out

    assert cli.main(["init"]) == 0
    assert "Kept existing" in capsys.readouterr().out

    monkeypatch.setattr(doctor, "check_ollama",
                        lambda cfg: [doctor.Check("Ollama", doctor.OK, "stub")])
    code = cli.main(["doctor"])
    out = capsys.readouterr().out
    assert "✓ Ollama" in out and "problem(s)" in out
    assert code == (1 if "✗" in out else 0)


def test_cli_doctor_fails_on_bad_config(hearth_home, capsys):
    path, _ = config.write_default()
    path.write_text("[schedule]\nhour = 99\n")
    assert cli.main(["doctor"]) == 1
    assert "hour must be" in capsys.readouterr().out


# --- images ---------------------------------------------------------------------------------

def _tags(*names):
    return _client(lambda req: httpx.Response(200, json={"models": [{"name": n} for n in names]}))


def test_image_model_is_checked_only_when_images_are_on():
    checks = doctor.check_ollama(_cfg(images=False), _tags("qwen3:4b"))
    assert "Image model" not in {c.name for c in checks}


def test_image_model_not_pulled_is_a_warning_with_the_pull_command():
    [*_, image] = doctor.check_ollama(_cfg(images=True), _tags("qwen3:4b"))
    assert image.name == "Image model" and image.status == doctor.WARN
    assert "ollama pull gemma3:4b" in image.fix


def test_image_model_pulled_matches_ignoring_case():
    cfg = _cfg(images=True)
    cfg.local.vision_model = "Gemma3:4B"
    [*_, image] = doctor.check_ollama(cfg, _tags("qwen3:4b", "gemma3:4b"))
    assert image.status == doctor.OK


def test_image_model_off_is_a_warning():
    cfg = _cfg(images=True)
    cfg.local.vision_model = ""
    [*_, image] = doctor.check_ollama(cfg, _tags("qwen3:4b"))
    assert image.status == doctor.WARN and "off" in image.detail


def test_text_recognition_is_read_only(hearth_home, monkeypatch):
    """doctor never builds the helper: it says whether it's built, or can be."""
    assert doctor.check_text_recognition(_cfg(images=False)) is None
    ran = []
    monkeypatch.setattr(doctor.subprocess, "run",
                        lambda args, **kw: ran.append(args) or
                        doctor.subprocess.CompletedProcess(args, 0, b"", b""))
    monkeypatch.setattr(doctor.sys, "platform", "darwin")
    from hearth import ocr
    monkeypatch.setattr(ocr, "SWIFTC", "/bin/sh")            # "exists"
    check = doctor.check_text_recognition(_cfg(images=True))
    assert check.status == doctor.OK and "first use" in check.detail
    assert ran == [[ocr.XCODE_SELECT, "-p"]]
    assert not (hearth_home / ".hearth" / "bin").exists()

    monkeypatch.setattr(ocr, "SWIFTC", str(hearth_home / "no-swiftc"))
    check = doctor.check_text_recognition(_cfg(images=True))
    assert check.status == doctor.FAIL and "xcode-select --install" in check.fix
