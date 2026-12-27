"""Build the VPS archive from an explicit list of deployment files."""
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

ROOT = Path(__file__).resolve().parent
FILES = """
bot.py audio.py spotify.py vk_music.py usage_stats.py resources.py recovery.py monitor.py
launcher.py vps.py telegram_panel.py youtube_session.py monitor.html requirements.txt docker-compose.yml docker-entrypoint.sh
Dockerfile .dockerignore .env.example maxvol-panel.service DEPLOY.md MONITOR.md
snapshot_vps.py RECOVERY.md release_control.py
""".split()


def build(dest=None):
    dest = dest or ROOT / "maxvol-release.zip"
    with ZipFile(dest, "w", compression=ZIP_DEFLATED) as archive:
        for name in FILES:
            content = (ROOT / name).read_text(encoding="utf-8-sig")
            archive.writestr(name, content.encode("utf-8"))
    with ZipFile(dest) as archive:
        assert archive.testzip() is None
        assert set(archive.namelist()) == set(FILES)
    print(dest)


if __name__ == "__main__":
    build()
