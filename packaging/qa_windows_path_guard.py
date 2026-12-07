from pathlib import Path, PureWindowsPath
import os
import shutil
import subprocess
import tempfile

source = Path(__file__).resolve().parent
with tempfile.TemporaryDirectory(prefix="sd-guard-", dir=os.environ["RUNNER_TEMP"]) as directory:
    root = Path(directory)
    packaging = root / "packaging"
    script = packaging / "installer" / "ultrarag.iss"
    bundle = packaging / "out" / "staffdeck"
    script.parent.mkdir(parents=True)
    (packaging / "assets").mkdir()
    shutil.copyfile(source / "assets/staffdeck.ico", packaging / "assets/staffdeck.ico")
    script.write_text((source / "installer/ultrarag.iss").read_text(encoding="utf-8").replace(
        "AppId=StaffDeck\n", "AppId=StaffDeckInstallerPathQAFixture\n"
    ), encoding="utf-8")
    relative = Path("computer-use", "fixture-" + "a" * 70, "window-" + "b" * 80 + ".md")
    file = bundle / relative
    file.parent.mkdir(parents=True)
    file.write_text("StaffDeck installer path fixture")
    expected_length = len(str(PureWindowsPath(relative)))
    env = {
        **os.environ, "VERSION": "1.0.0-preview", "WINDOWS_VERSION_INFO_VERSION": "1.0.0.0",
        "WINDOWS_SIGN_ENABLED": "0", "STAFFDECK_WINDOWS_PAYLOAD_PATH_LENGTH": str(expected_length),
    }
    candidates = [
        Path(os.environ[variable]) / "Inno Setup 6/ISCC.exe"
        for variable in ("ProgramFiles(x86)", "ProgramFiles")
    ]
    compiler = next(path for path in candidates if path.is_file())
    subprocess.run([str(compiler), "/Q", str(script)], env=env, timeout=90, check=True)
    installer = packaging / "out/StaffDeck-setup.exe"
    long_directory = root / ("deeper-" + "d" * 100)
    assert len(str(long_directory / relative)) >= 260
    log = root / "installer-guard.log"

    def install(target):
        return subprocess.run([
            str(installer), "/VERYSILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/SP-",
            f"/DIR={target}", f"/LOG={log}",
        ], timeout=45)

    result = install(long_directory)
    assert result.returncode == 7, (result.returncode, log.read_text(encoding="utf-8-sig"))
    assert "The StaffDeck installation folder path is too long." in log.read_text(encoding="utf-8-sig")
    assert not (long_directory / relative).exists(), "Setup wrote files before validating the path."
    print("The installer explained the long path and stopped before writing files.", flush=True)
    short_directory = root / "app"
    assert len(str(short_directory / relative)) < 260
    result = install(short_directory)
    assert result.returncode == 0, (result.returncode, log.read_text(encoding="utf-8-sig"))
    assert (short_directory / relative).read_text() == "StaffDeck installer path fixture"
    print("The same installer successfully installed the file at a supported path.", flush=True)
