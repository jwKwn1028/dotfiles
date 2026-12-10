#!/usr/bin/python3
"""Check package sources and retry behavior using isolated chezmoi state."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import tomllib
import unittest


ROOT = Path(__file__).resolve().parents[3]
if not (ROOT / ".chezmoidata/packages.toml").is_file() and shutil.which("chezmoi"):
    result = subprocess.run(["chezmoi", "source-path"], text=True, capture_output=True)
    if result.returncode == 0:
        ROOT = Path(result.stdout.strip())

SCRIPTS = ROOT / ".chezmoiscripts"


class ProvisioningTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.chezmoi = shutil.which("chezmoi")
        manifest = ROOT / ".chezmoidata/packages.toml"
        if not cls.chezmoi or not manifest.is_file():
            raise unittest.SkipTest("chezmoi source state is unavailable")
        cls.packages = tomllib.loads(manifest.read_text())["packages"]

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="provisioning-retry-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.destination = self.root / "destination"
        self.bin = self.root / "bin"
        for directory in (self.source, self.destination, self.bin):
            directory.mkdir()
        self.config = self.root / "config.toml"
        self.config.write_text("")
        self.log = self.root / "attempts"
        self.env = dict(os.environ, HOME=str(self.destination),
                        PATH=f"{self.bin}:/usr/bin:/bin",
                        ATTEMPT_LOG=str(self.log), SIMULATE_FAILURE="0")
        mock = self.bin / "flatpak"
        mock.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = list ]; then\n'
            '  [ -z "${FLATPAK_INSTALLED:-}" ] || printf "%s\\n" $FLATPAK_INSTALLED\n'
            '  exit 0\n'
            'fi\n'
            'if [ "$1" = install ]; then\n'
            '  printf "%s\\n" "$*" >> "$ATTEMPT_LOG"\n'
            '  [ "$SIMULATE_FAILURE" = 0 ] || exit 42\n'
            'fi\nexit 0\n'
        )
        mock.chmod(0o755)

    def command(self, source):
        return [self.chezmoi, "--config", str(self.config), "--source", str(source),
                "--destination", str(self.destination), "--persistent-state",
                str(self.root / "state.boltdb"), "--cache", str(self.root / "cache")]

    def mock(self, name, body, interpreter="/bin/sh"):
        path = self.bin / name
        path.write_text(f"#!{interpreter}\n{body}")
        path.chmod(0o755)

    def render(self, machine_class="desktop", *,
               script_name="run_once_after_20-install-flatpaks.sh", data=None):
        template = SCRIPTS / f"{script_name}.tmpl"
        overrides = {"class": machine_class}
        overrides.update(data or {})
        result = subprocess.run(
            self.command(ROOT) + ["execute-template", "--override-data",
                                  json.dumps(overrides)],
            input=template.read_text(), text=True, capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        script = self.source / ".chezmoiscripts" / script_name
        script.parent.mkdir(exist_ok=True)
        script.write_text(result.stdout)

    def apply(self, failure="0"):
        return subprocess.run(self.command(self.source) + ["apply"],
                              env=dict(self.env, SIMULATE_FAILURE=failure),
                              text=True, capture_output=True, timeout=15)

    def attempts(self):
        return self.log.read_text().splitlines() if self.log.exists() else []

    def test_noble_package_sources(self):
        self.assertIn("fastfetch", self.packages["apt"]["common"])
        self.assertIn("ppa:zhangsongcui3371/fastfetch", self.packages["apt"]["ppas"])
        self.assertNotIn("taskwarrior-tui", self.packages["apt"]["common"])
        self.assertIn({"crate": "taskwarrior-tui", "bin": "taskwarrior-tui"},
                      self.packages["cargo"]["registry"])
        self.assertNotIn("taskwarrior", self.packages["apt"]["common"])

    def test_desktop_class_installs_flatpak(self):
        self.assertIn("flatpak", self.packages["apt"]["desktop"])
        self.assertIn("latexmk", self.packages["apt"]["desktop"])
        installer = SCRIPTS / "run_once_before_10-install-apt-packages.sh.tmpl"
        self.assertIn("range .packages.apt.desktop", installer.read_text())

    def test_archive_and_appimage_packages_follow_ubuntu_base(self):
        script = "run_once_before_10-install-apt-packages.sh"
        cases = (
            ("linuxmint", "noble", "zena", "desktop", True),
            ("linuxmint", "resolute", "adrien", "desktop", True),
            ("ubuntu", None, "resolute", "desktop", True),
            ("ubuntu", None, "jammy", "desktop", False),
            ("debian", None, "bookworm", "desktop", False),
            ("linuxmint", None, "unknown", "desktop", False),
            ("linuxmint", "noble", "zena", "server", True),
        )
        for distro, ubuntu_codename, version_codename, machine_class, noble_or_resolute in cases:
            with self.subTest(distro=distro, base=ubuntu_codename, version=version_codename,
                              machine_class=machine_class):
                self.render(machine_class, script_name=script, data={"chezmoi": {"osRelease": {
                    "id": distro, "ubuntuCodename": ubuntu_codename, "versionCodename": version_codename,
                }}})
                rendered = (self.source / ".chezmoiscripts" / script).read_text()
                self.assertIn('"7zip"', rendered)
                self.assertEqual('"p7zip-full"' in rendered, not noble_or_resolute)
                self.assertEqual('"libfuse2t64"' in rendered, noble_or_resolute and machine_class == "desktop")

    def test_codex_parser_dependencies(self):
        self.assertTrue({"python3", "python3-tomlkit"} <= set(self.packages["apt"]["common"]))
        merger = ROOT / "private_dot_codex/modify_private_config.toml"
        self.assertEqual(merger.read_text().splitlines()[0], "#!/usr/bin/python3")

    def test_browserpass_replaces_the_legacy_helium_link(self):
        home = self.destination
        manifest = "com.github.browserpass.native.json"
        helium = home / ".config/net.imput.helium/NativeMessagingHosts" / manifest
        helium.parent.mkdir(parents=True)
        legacy = self.root / manifest
        legacy.write_text('{"legacy": true}\n')
        helium.symlink_to(legacy)
        self.render(script_name="run_onchange_after_59-configure-browserpass.sh", data={
            "chezmoi": {"os": "linux", "arch": "amd64", "homeDir": str(home)},
        })

        result = self.apply()
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(helium.is_symlink())

        host = home / ".local/lib/browserpass/browserpass-native"
        host.parent.mkdir(parents=True)
        host.write_text("#!/bin/sh\nexit 0\n")
        host.chmod(0o755)
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(helium.is_symlink())
        self.assertEqual(json.loads(legacy.read_text()), {"legacy": True})
        self.assertEqual(json.loads(helium.read_text())["path"], str(host))

        zen_app = home / ".var/app/app.zen_browser.zen"
        zen_manifest = zen_app / ".mozilla/native-messaging-hosts" / manifest
        self.assertEqual(json.loads(zen_manifest.read_text())["path"],
                         str(home / ".zen/browserpass-native-host"))
        self.assertTrue(os.access(zen_app / ".zen/browserpass-native-host", os.X_OK))

    def test_failed_install_retries_until_success(self):
        self.render()
        result = self.apply("1")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self.attempts()), 1)
        self.assertEqual(self.attempts()[0], "install -y --noninteractive flathub "
                         + " ".join(self.packages["flatpak"]["apps"]))
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.attempts()), 2)
        result = self.apply("1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.attempts()), 2)

    def test_flatpak_installs_only_missing_apps(self):
        apps = self.packages["flatpak"]["apps"]
        self.env["FLATPAK_INSTALLED"] = apps[0]
        self.render()
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.attempts(),
                         ["install -y --noninteractive flathub " + " ".join(apps[1:])])

    def test_flatpak_skips_installed_apps(self):
        self.env["FLATPAK_INSTALLED"] = " ".join(self.packages["flatpak"]["apps"])
        self.render()
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nothing to do", result.stdout)
        self.assertEqual(self.attempts(), [])

    def apt_fixture(self, installed):
        self.mock("dpkg-query", '''
shift 2
for package; do
    case " $DPKG_INSTALLED " in *" $package "*) printf 'ii  %s\\n' "$package" ;; esac
done
''')
        self.mock("sudo", '''
printf '%s\\n' "$*" >> "$ATTEMPT_LOG"
''')
        self.mock("add-apt-repository", "exit 0\n")
        sources = self.root / "sources.list.d"
        sources.mkdir()
        (sources / "present-one-noble.list").write_text(
            "deb https://ppa.launchpadcontent.net/present/one/ubuntu noble main\n"
            "# deb https://ppa.launchpadcontent.net/absent/two/ubuntu noble main\n")
        self.env.update(DPKG_INSTALLED=installed, APT_SOURCES_DIR=str(sources))
        self.render(script_name="run_once_before_10-install-apt-packages.sh",
                    data={"desktopProfile": "linuxmint-i3-x11", "packages": {"apt": {
                        "ppas": ["ppa:present/one", "ppa:absent/two"],
                        "common": ["a", "b"], "laptop": [], "desktop": ["c"], "i3_x11": ["d"],
                        "legacy_common": [], "ubuntu_base_desktop": [],
                    }}})
        return sources

    def test_apt_installs_only_missing_packages_and_ppas(self):
        self.apt_fixture("a c")
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.attempts(), ["add-apt-repository -y ppa:absent/two",
                                           "apt-get update -qq", "apt-get install -y b d"])

    def test_apt_skips_sudo_when_nothing_is_missing(self):
        sources = self.apt_fixture("a b c d")
        (sources / "absent-two.sources").write_text(
            "Types: deb\nURIs: https://ppa.launchpadcontent.net/absent/two/ubuntu/\n")
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("nothing to do", result.stdout)
        self.assertEqual(self.attempts(), [])

    def test_missing_flatpak_remains_pending(self):
        self.render()
        isolated = self.root / "isolated-bin"
        isolated.mkdir()
        (isolated / "bash").symlink_to(shutil.which("bash"))
        self.env["PATH"] = str(isolated)
        result = self.apply()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("flatpak is required", result.stderr)
        (isolated / "flatpak").symlink_to(self.bin / "flatpak")
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.attempts()), 1)

    def test_failed_yazi_install_retries_until_success(self):
        self.mock("ya", '''
printf '%s\\n' "$*" >> "$ATTEMPT_LOG"
[ "$SIMULATE_FAILURE" = 0 ] || exit 42
''')
        self.render(script_name="run_onchange_after_35-install-yazi-plugins.sh")
        result = self.apply("1")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.attempts(), ["pkg install"])
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.attempts(), ["pkg install", "pkg install"])
        result = self.apply("1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.attempts()), 2)

    def test_server_skips_desktop_apps(self):
        self.render("server")
        result = self.apply("1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.attempts(), [])

    def assert_cargo_retry(self, failing_binary):
        self.env.update(TEST_BIN=str(self.bin), FAILING_CARGO_BIN=failing_binary)
        self.mock("cargo", '''
if [ "$2" = --git ]; then binary=retry-test-git; else binary=retry-test-registry; fi
printf '%s\\n' "$binary" >> "$ATTEMPT_LOG"
if [ "$SIMULATE_FAILURE" = 1 ] && [ "$binary" = "$FAILING_CARGO_BIN" ]; then
    exit 42
fi
printf '#!/bin/sh\\nexit 0\\n' > "$TEST_BIN/$binary"
chmod +x "$TEST_BIN/$binary"
''')
        for name in ("starship", "zoxide", "uv"):
            self.mock(name, "exit 0\n")
        (self.destination / "miniconda3").mkdir()
        self.render("server", script_name="run_once_after_30-install-cli-tools.sh",
                    data={"packages": {"cargo": {
                        "registry": [{"crate": "retry-test", "bin": "retry-test-registry"}],
                        "git": [{"url": "https://example.invalid/retry.git",
                                 "bin": "retry-test-git", "package": "retry-test"}],
                    }}})
        result = self.apply("1")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("provisioning incomplete", result.stderr)
        self.assertEqual(self.attempts(), ["retry-test-registry", "retry-test-git"])
        successful = "retry-test-git" if failing_binary == "retry-test-registry" else "retry-test-registry"
        self.assertTrue((self.bin / successful).is_file())
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.attempts(), ["retry-test-registry", "retry-test-git", failing_binary])
        result = self.apply("1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.attempts()), 3)

    def test_uv_tool_failure_retries(self):
        self.env.update(TEST_BIN=str(self.bin))
        self.mock("uv", '''
printf '%s\\n' "$*" >> "$ATTEMPT_LOG"
[ "$SIMULATE_FAILURE" = 0 ] || exit 42
printf '#!/bin/sh\\nexit 0\\n' > "$TEST_BIN/retry-test-tool"
chmod +x "$TEST_BIN/retry-test-tool"
''')
        for name in ("cargo", "starship", "zoxide"):
            self.mock(name, "exit 0\n")
        (self.destination / "miniconda3").mkdir()
        self.render("server", script_name="run_once_after_30-install-cli-tools.sh", data={"packages": {
            "cargo": {"registry": [], "git": []},
            "uv": {"tools": [{"package": "retry-test-tool", "bin": "retry-test-tool"}]},
        }})
        result = self.apply("1")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("provisioning incomplete", result.stderr)
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue((self.bin / "retry-test-tool").is_file())
        self.assertEqual(self.attempts(), ["tool install --managed-python retry-test-tool"] * 2)

    def test_helix_python_commands_are_uv_tools(self):
        languages = tomllib.loads((ROOT / "dot_config/helix/languages.toml").read_text())
        python = next(language for language in languages["language"] if language["name"] == "python")
        commands = {languages["language-server"][name]["command"] for name in python["language-servers"]}
        commands.add(python["formatter"]["command"])
        self.assertLessEqual(commands, {tool["bin"] for tool in self.packages["uv"]["tools"]})

    def test_registry_cargo_failure_retries(self):
        self.assert_cargo_retry("retry-test-registry")

    def test_git_cargo_failure_retries(self):
        self.assert_cargo_retry("retry-test-git")

    def btop_fixture(self):
        source = self.packages["source"]["btop"]
        self.env.update(BTOP_COMMIT=source["commit"], BTOP_TAG=source["tag"])
        self.mock("dpkg-query", "printf 'install ok installed'\n")
        self.mock("git", '''
if [ "$1" = clone ]; then
    printf 'clone\\n' >> "$ATTEMPT_LOG"
    for last; do :; done
    mkdir -p "$last"
else
    printf '%s\\n' "$BTOP_COMMIT"
fi
''')
        self.mock("make", '''
import os
from pathlib import Path
import sys
install = "install" in sys.argv
with open(os.environ["ATTEMPT_LOG"], "a") as stream:
    stream.write(("install" if install else "build") + "\\n")
if os.environ["SIMULATE_FAILURE"] == "1":
    sys.exit(42)
if install:
    binary = Path(os.environ["HOME"]) / ".local/bin/btop"
    binary.parent.mkdir(parents=True, exist_ok=True)
    version = os.environ["BTOP_TAG"].removeprefix("v")
    commit = os.environ["BTOP_COMMIT"][:7]
    binary.write_text(f"#!/bin/sh\\nprintf 'btop version: {version}+{commit}\\\\n'\\n")
    binary.chmod(0o755)
else:
    for required in ("CXX=g++-14", "GPU_SUPPORT=true", "INTEL_GPU_SUPPORT=true"):
        if required not in sys.argv:
            sys.exit("missing build option: " + required)
''', interpreter="/usr/bin/python3")
        self.render(script_name="run_once_after_97-build-btop.sh")

    def test_btop_build_failure_retries_before_installing(self):
        self.btop_fixture()
        result = self.apply("1")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.attempts(), ["clone", "build"])
        self.assertFalse((self.destination / ".local/bin/btop").exists())
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.attempts(), ["clone", "build", "clone", "build", "install"])
        result = self.apply("1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.attempts()), 5)

    def test_btop_rejects_changed_source_tag(self):
        self.btop_fixture()
        self.env["BTOP_COMMIT"] = "0" * 40
        result = self.apply()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not the pinned", result.stderr)
        self.assertEqual(self.attempts(), ["clone"])

    def test_btop_installs_missing_dependencies_with_sudo(self):
        self.btop_fixture()
        self.mock("dpkg-query", "exit 1\n")
        self.mock("sudo", '''
printf '%s\\n' "$*" >> "$ATTEMPT_LOG"
''')
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.attempts()[0], "apt-get update -qq")
        self.assertEqual(self.attempts()[1], "apt-get install -y --no-install-recommends "
                         + " ".join(self.packages["source"]["btop"]["build_deps"]))
        self.assertEqual(self.attempts()[2:], ["clone", "build", "install"])

    def test_btop_skips_existing_pinned_build(self):
        self.btop_fixture()
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        (self.root / "state.boltdb").unlink()
        result = self.apply("1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("already installed", result.stdout)
        self.assertEqual(self.attempts(), ["clone", "build", "install"])

    def font_fixture(self):
        self.mock("curl", '''
printf '%s\\n' "$4" >> "$ATTEMPT_LOG"
[ "$SIMULATE_FAILURE" = 0 ] || exit 22
printf '%s' "$4" > "$3"
''')
        self.mock("unzip", '''
import os
from pathlib import Path
import sys
if os.environ.get("UNPACK_FAILURE") == "1":
    sys.exit(1)
url = Path(sys.argv[2]).read_text()
fonts = {
    "JuliaMono": {"JuliaMono-Regular.ttf": "JuliaMono"},
    "NanumGothicCoding": {"NanumGothicCoding.ttf": "NanumGothicCoding"},
    "JetBrainsMono": {"JetBrainsMono.ttf": "JetBrainsMono Nerd Font"},
}
files = next((files for name, files in fonts.items() if name in url), {
    "NewCMSans10-Regular.otf": "NewComputerModernSans10",
    "NewCMMath-Regular.otf": "NewComputerModernMath",
})
directory = Path(sys.argv[4])
directory.mkdir(parents=True)
for name, family in files.items():
    (directory / name).write_text(family)
''', interpreter="/usr/bin/python3")
        self.mock("fc-list", '''
import os
from pathlib import Path
if os.environ.get("UNRESOLVED_FONTS") != "1":
    for font in (Path(os.environ["HOME"]) / ".local/share/fonts").rglob("*"):
        if font.is_file():
            print(font.read_text())
''', interpreter="/usr/bin/python3")
        self.mock("fc-cache", "exit 0\n")
        self.render(script_name="run_once_after_50-install-fonts.sh")
        return 3 + len(self.packages["fonts"]["archives"])

    def test_font_download_failure_retries(self):
        count = self.font_fixture()
        result = self.apply("1")
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("Font provisioning incomplete", result.stderr)
        self.assertEqual(len(self.attempts()), count)
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.attempts()), count * 2)
        result = self.apply("1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.attempts()), count * 2)

    def test_font_unpack_failure_retries(self):
        count = self.font_fixture()
        self.env["UNPACK_FAILURE"] = "1"
        result = self.apply()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(len(self.attempts()), count)
        self.env["UNPACK_FAILURE"] = "0"
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.attempts()), count * 2)

    def test_unresolved_fonts_remain_pending(self):
        count = self.font_fixture()
        self.env["UNRESOLVED_FONTS"] = "1"
        result = self.apply()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("still unresolved", result.stderr)
        self.assertEqual(len(self.attempts()), count)
        self.env["UNRESOLVED_FONTS"] = "0"
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.attempts()), count)

    def git(self, *args, cwd):
        return subprocess.run(["git", "-c", "user.name=test", "-c", "user.email=test@example.invalid",
                               *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def project_origin(self):
        """A two-commit repository whose installer logs the commit it ran at."""
        origin = self.root / "origin"
        origin.mkdir()
        self.git("init", "-q", cwd=origin)
        installer = origin / "install.sh"
        installer.write_text('#!/bin/sh\nprintf "%s %s\\n" "$(git rev-parse --short HEAD)" "$*" >>"$ATTEMPT_LOG"\n')
        installer.chmod(0o755)
        commits = []
        for name in ("install.sh", "later"):
            (origin / name).touch()
            self.git("add", name, cwd=origin)
            self.git("commit", "-qm", name, cwd=origin)
            commits.append(self.git("rev-parse", "HEAD", cwd=origin))
        return origin, commits

    def render_project(self, origin, commit):
        self.render(script_name="run_once_after_99-clone-projects.sh", data={"packages": {"git": {"demo": {
            "repo": "demo", "url": f"file://{origin}", "commit": commit, "dir": "projects/demo",
            "install": ["./install.sh", "--no-config"]}}}})

    def test_project_clones_the_pin_then_keeps_your_checkout(self):
        origin, (first, second) = self.project_origin()
        checkout = self.destination / "projects/demo"
        self.render_project(origin, first)
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=checkout), first)
        self.assertEqual(self.attempts(), [f"{first[:7]} --no-config"])
        # Work in the checkout survives a moved pin; only the installer reruns there.
        self.git("switch", "-qc", "work", cwd=checkout)
        (checkout / "mine").touch()
        self.render_project(origin, second)
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("keeping your checkout", result.stdout)
        self.assertEqual(self.git("branch", "--show-current", cwd=checkout), "work")
        self.assertTrue((checkout / "mine").exists())
        self.assertEqual(self.attempts(), [f"{first[:7]} --no-config"] * 2)

    def test_project_pin_that_cannot_be_checked_out_leaves_nothing(self):
        origin, (first, _) = self.project_origin()
        self.render_project(origin, "0" * 40)
        result = self.apply()
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertIn("not provisioned: demo", result.stderr)
        self.assertEqual(list((self.destination / "projects").iterdir()), [])
        self.assertEqual(self.attempts(), [])
        self.render_project(origin, first)
        result = self.apply()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.git("rev-parse", "HEAD", cwd=self.destination / "projects/demo"), first)


if __name__ == "__main__":
    unittest.main()
