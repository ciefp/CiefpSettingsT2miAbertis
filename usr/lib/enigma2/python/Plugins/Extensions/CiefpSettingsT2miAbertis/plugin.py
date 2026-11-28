import os
import platform
import shutil
import json
import re
import time
import subprocess
from datetime import datetime
from urllib.request import urlopen

from enigma import eConsoleAppContainer, eDVBDB, eTimer

from Screens.MessageBox import MessageBox
from Screens.Screen import Screen
from Components.ActionMap import ActionMap
from Components.Label import Label
from Components.Button import Button
from Tools.Directories import resolveFilename, SCOPE_PLUGINS
from Plugins.Plugin import PluginDescriptor


PLUGIN_VERSION = "3.4"
PLUGIN_NAME = "CiefpSettingsT2miAbertis"
ICON_PATH = "/usr/lib/enigma2/python/Plugins/Extensions/CiefpSettingsT2miAbertis/icon.png"

# Motor settings ZIPs repo (multiple zips exist; we pick the newest date for the chosen prefix)
GITHUB_ZIPPED_ROOT_API = "https://api.github.com/repos/ciefp/ciefpsettings-enigma2-zipped/contents/"
MOTOR_ZIP_PATTERN = re.compile(r"^ciefp-E2-75E-34W-(\d{2}\.\d{2}\.\d{4})\.zip$", re.IGNORECASE)

LOG_FILE = "/var/log/ciefp_installer.log"
BOOT_LOG_FILE = "/var/log/astra-sm-boot.log"
MIN_FREE_KB = 10 * 1024  # 10 MB minimum free space before copy
CMD_TIMEOUT_MS = 120000  # default 120s timeout for async commands


class CiefpSettingsT2miAbertis(Screen):
    skin = """
    <screen name="CiefpSettingsT2miAbertis" position="center,center" size="1920,1080"  backgroundColor="#011a2e" >
    
        <!-- NASLOV SA ZELENOM POZADINOM -->
        <widget name="plugin_title" position="0,20" size="1920,60" font="Bold;42" 
            halign="center" valign="center" backgroundColor="#012e01" foregroundColor="#FFFFFF" 
            transparent="0" zPosition="2" />
            
        <widget name="info" position="50,100" size="780,650" font="Regular;24" valign="center" halign="left" backgroundColor="#011a2e" />
        <ePixmap pixmap="/usr/lib/enigma2/python/Plugins/Extensions/CiefpSettingsT2miAbertis/t2miabertis.png" position="900,100" size="1000,650" alphatest="on" />

        <!-- STATUS -->
        <widget name="status" position="20,670" size="1880,290" font="Bold;28" 
            valign="center" halign="center" foregroundColor="#d5fa02" transparent="1" zPosition="2" />

        <!-- SEPARATORI -->
        <widget name="separator1" position="0,90" size="1920,3" backgroundColor="#d5fa02" zPosition="1" />
        <widget name="separator2" position="0,770" size="1920,3" backgroundColor="#d5fa02" zPosition="1" />
        <widget name="separator3" position="0,850" size="1920,3" backgroundColor="#d5fa02" zPosition="1" />

        <!-- BUTTONI -->
        <widget name="key_red" position="20,870" size="455,60" font="Bold;28"
            halign="center" valign="center" foregroundColor="#FFFFFF" backgroundColor="#a00000" zPosition="2" />
        <ePixmap pixmap="skin_default/buttons/red.png" position="20,870" size="455,60" alphatest="blend" zPosition="1" />

        <widget name="key_green" position="490,870" size="455,60" font="Bold;28"
            halign="center" valign="center" foregroundColor="#FFFFFF" backgroundColor="#00a000" zPosition="2" />
        <ePixmap pixmap="skin_default/buttons/green.png" position="490,870" size="455,60" alphatest="blend" zPosition="1" />

        <widget name="key_yellow" position="960,870" size="455,60" font="Bold;28"
            halign="center" valign="center" foregroundColor="#FFFFFF" backgroundColor="#a09d00" zPosition="2" />
        <ePixmap pixmap="skin_default/buttons/yellow.png" position="960,870" size="455,60" alphatest="blend" zPosition="1" />

        <widget name="key_blue" position="1430,870" size="470,60" font="Bold;26"
            halign="center" valign="center" foregroundColor="#FFFFFF" backgroundColor="#0000a0" zPosition="2" />
        <ePixmap pixmap="skin_default/buttons/blue.png" position="1430,870" size="470,60" alphatest="blend" zPosition="1" />

        <!-- STATUSNA TRAKA -->
        <widget name="statusbar" position="0,950" size="1920,50" font="Regular;24" 
            halign="center" valign="center" backgroundColor="#012e01" foregroundColor="#d5fa02" zPosition="2" />
    </screen>
    """.format(version=PLUGIN_VERSION)

    def __init__(self, session):
        self.session = session
        Screen.__init__(self, session)

        self._container = None
        self._on_cmd_done = None
        self._cmd_timeout_timer = None

        # Install timing + state
        self._install_start_time = 0.0
        self._astra_preinstalled = None
        self._copy_attempt = 0
        self._max_copy_attempts = 2
        self._last_motor_version = None
        self._libaio_version = None
        self._runtime_ok = None

        # Retry timer for copy step
        self._retry_timer = eTimer()
        try:
            self._retry_timer_conn = self._retry_timer.timeout.connect(self._retryCopyNow)
        except Exception:
            self._retry_timer.callback.append(self._retryCopyNow)

        self.setupUI()
        self.showPrompt()

    def setupUI(self):
        self["plugin_title"] = Label("..:: CiefpSettings T2mi Abertis Installer (v%s) ::" % PLUGIN_VERSION)
        self["info"] = Label("Initializing plugin...")
        self["status"] = Label("")
        self["statusbar"] = Label(
            "v%s | GREEN install | BLUE motor | Thanks @dniestre for ARM64 testing" % PLUGIN_VERSION
        )

        self["key_red"] = Button("Exit")
        self["key_green"] = Button("Install")
        self["key_yellow"] = Button("Update")
        self["key_blue"] = Button("Motor Settings\n(ciefp-E2-75E-34W)")

        # Separatori
        self["separator1"] = Label()
        self["separator2"] = Label()
        self["separator3"] = Label()

        self["actions"] = ActionMap(["ColorActions", "SetupActions"], {
            "red": self.exitPlugin,
            "green": self.startInstallation,
            "yellow": self.runUpdate,
            "blue": self.installMotorSettings,
            "cancel": self.close
        }, -1)

    def showPrompt(self):
        self["info"].setText(
            "GREEN (Install):\n"
            "- ARM64: bundled files + libaio1 check (auto opkg)\n"
            "- ARM/MIPS: checks/installs astra-sm via opkg\n"
            "- Stops Astra-SM, copies config/scripts, starts it\n"
            "- Post-start verification (pgrep + port 9999)\n"
            "- Registers Astra-SM for automatic boot\n"
            "  (systemctl enable / rc.local / rcN.d)\n"
            "- Auto retry on clean install (30s)\n\n"
            "BLUE (Motor Settings):\n"
            "- Download latest 'ciefp-E2-75E-34W' ZIP from GitHub\n"
            "- Install to /etc/enigma2 (+ satellites.xml if present)\n"
            "- Reload servicelist & bouquets (+ optional GUI restart)\n\n"
            "YELLOW (Update):\n"
            "- Update installer script\n\n"
            "Log files:\n"
            "  %s\n"
            "  %s\n\n"
            "ARM64 tested by @dniestre (Dreambox Two / OpenATV 8.1)"
            % (LOG_FILE, BOOT_LOG_FILE)
        )
        self["status"].setText("Awaiting your choice.")

    # -------------------------
    # Helpers (logging + info)
    # -------------------------
    def _write_log(self, message):
        try:
            line = "[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), message)
            print("[CiefpInstaller] " + message)
            with open(LOG_FILE, "a") as f:
                f.write(line)
        except Exception:
            pass

    def _get_image_version(self):
        for path in ("/etc/image-version", "/etc/openatv-version", "/etc/issue"):
            try:
                if os.path.exists(path):
                    with open(path, "r") as f:
                        txt = f.read().strip()
                    if txt:
                        return (txt[:120] + "...") if len(txt) > 120 else txt
            except Exception:
                continue
        return "unknown"

    def _format_elapsed(self, start_time):
        if not start_time:
            return "unknown"
        elapsed = time.time() - start_time
        return "<1s" if elapsed < 1.0 else "%ds" % int(elapsed)

    def _get_architecture(self):
        """Detect system architecture for binary selection"""
        machine = platform.machine().lower()
        if machine in ["aarch64", "arm64"]:
            return "arm64"
        elif machine in ["arm", "armv6l", "armv7", "armv7l", "armv8l"]:
            return "arm"
        elif machine in ["mips", "mips64"]:
            return "mips"
        else:
            return None

    def _get_free_kb(self, path="/"):
        try:
            st = os.statvfs(path)
            return (st.f_bavail * st.f_frsize) // 1024
        except Exception:
            return None

    # -------------------------
    # Non-blocking shell runner (with timeout)
    # -------------------------
    def runCommandAsync(self, command, done_cb=None, status_text=None, timeout_ms=None):
        if status_text:
            self["status"].setText(status_text)

        if self._container is not None:
            self["status"].setText("Busy, please wait...")
            return

        self._on_cmd_done = done_cb
        self._container = eConsoleAppContainer()
        self._container.appClosed.append(self._commandFinished)

        # Timeout timer
        self._cmd_timeout_timer = eTimer()
        try:
            self._cmd_timeout_timer_conn = self._cmd_timeout_timer.timeout.connect(self._commandTimedOut)
        except Exception:
            self._cmd_timeout_timer.callback.append(self._commandTimedOut)
        try:
            self._cmd_timeout_timer.start(timeout_ms or CMD_TIMEOUT_MS, True)
        except Exception:
            self._cmd_timeout_timer.start(timeout_ms or CMD_TIMEOUT_MS, 1)

        try:
            self._container.execute(command)
        except Exception as e:
            self._stop_cmd_timeout()
            self._container = None
            self._on_cmd_done = None
            self["status"].setText("Command start failed: %s" % str(e))

    def _stop_cmd_timeout(self):
        try:
            if self._cmd_timeout_timer:
                self._cmd_timeout_timer.stop()
        except Exception:
            pass
        self._cmd_timeout_timer = None

    def _commandTimedOut(self):
        self._write_log("Command timed out -> killing container")
        self["status"].setText("Command timed out. Killing process...")
        try:
            if self._container:
                self._container.kill()
        except Exception:
            pass

    def _commandFinished(self, retval):
        self._stop_cmd_timeout()
        cb = self._on_cmd_done
        self._container = None
        self._on_cmd_done = None
        if cb:
            try:
                cb(retval)
            except Exception as e:
                self["status"].setText("Callback error: %s" % str(e))

    # -------------------------
    # Safe copy for executables
    # -------------------------
    def safe_copy_executable(self, src, dest, mode=0o755):
        tmp = dest + ".new"
        shutil.copy2(src, tmp)
        os.chmod(tmp, mode)
        os.rename(tmp, dest)

    def _stop_astra_cmd(self):
        return (
            "if [ -x /etc/init.d/astra-sm ]; then /etc/init.d/astra-sm stop >/dev/null 2>&1; fi; "
            "systemctl stop astra-sm >/dev/null 2>&1; "
            "killall -9 astra >/dev/null 2>&1; "
            "killall -9 astra-sm >/dev/null 2>&1; "
            "sleep 1; "
        )

    def _start_astra_cmd(self):
        return (
            "sysctl -p /etc/sysctl.conf >/dev/null 2>&1; "
            "systemctl start astra-sm >/dev/null 2>&1 || "
            "if [ -x /etc/init.d/astra-sm ]; then /etc/init.d/astra-sm start >/dev/null 2>&1; fi; "
        )

    def _verify_astra_cmd(self):
        # exit 0 samo ako astra proces radi I sluša na 9999
        return (
            "pgrep -x astra >/dev/null 2>&1 || pgrep -f '/usr/bin/astra' >/dev/null 2>&1 || exit 1; "
            "sleep 2; "
            "netstat -ltn 2>/dev/null | grep -q ':9999 ' && exit 0; "
            "ss -ltn 2>/dev/null | grep -q ':9999 ' && exit 0; "
            "exit 1; "
        )

    def _libaio_version_cmd(self):
        # Pokušava da izvuče verziju libaio1 iz opkg; ako ne uspe, prazan string
        return "opkg list-installed 2>/dev/null | grep '^libaio1 ' | awk '{print $3}'"

    # -------------------------
    # Boot registration (systemctl enable / rc.local / rcN.d)
    # -------------------------
    def _enable_astra_boot_cmd(self):
        # Trostruka zaštita:
        # 1) systemctl enable (ako init skripta ima LSB header)
        # 2) update-rc.d defaults + ručni rcN.d symlinkovi
        # 3) rc.local fallback
        return (
            "LOG=%s; "
            "echo \"[$(date)] boot registration start\" >> $LOG; "
            # --- Pokušaj systemctl enable ---
            "if command -v systemctl >/dev/null 2>&1 && systemctl enable astra-sm >/dev/null 2>&1; then "
            "  echo \"[$(date)] systemctl enable astra-sm: OK\" >> $LOG; "
            "  ENABLED=1; "
            "else "
            "  echo \"[$(date)] systemctl enable astra-sm: FAILED\" >> $LOG; "
            "  ENABLED=0; "
            "fi; "
            # --- update-rc.d defaults (SysV) ---
            "if [ -x /usr/sbin/update-rc.d ]; then "
            "  if update-rc.d astra-sm defaults >/dev/null 2>&1; then "
            "    echo \"[$(date)] update-rc.d astra-sm defaults: OK\" >> $LOG; "
            "    ENABLED=1; "
            "  else "
            "    echo \"[$(date)] update-rc.d astra-sm defaults: FAILED\" >> $LOG; "
            "  fi; "
            "fi; "
            # --- Ručni rcN.d symlinkovi (S99) ---
            "for rl in 2 3 4 5; do "
            "  if [ -d /etc/rc${rl}.d ] && [ -x /etc/init.d/astra-sm ]; then "
            "    [ -e /etc/rc${rl}.d/S99astra-sm ] || "
            "    ln -sf ../init.d/astra-sm /etc/rc${rl}.d/S99astra-sm 2>/dev/null; "
            "  fi; "
            "done; "
            "if [ -e /etc/rc3.d/S99astra-sm ] || [ -e /etc/rc2.d/S99astra-sm ]; then "
            "  echo \"[$(date)] rcN.d S99astra-sm: OK\" >> $LOG; "
            "  ENABLED=1; "
            "fi; "
            # --- rc.local fallback (ako ništa od gore nije uspelo) ---
            "if [ \"$ENABLED\" = \"0\" ]; then "
            "  RC=/etc/rc.local; "
            "  [ -f $RC ] || { echo '#!/bin/sh' > $RC; chmod 755 $RC; }; "
            "  if ! grep -q 'astra-sm-boot' $RC 2>/dev/null; then "
            "    sed -i '/^exit 0/d' $RC 2>/dev/null; "
            "    echo '# astra-sm-boot (added by CiefpSettingsT2miAbertis)' >> $RC; "
            "    echo '( sleep 5; /etc/init.d/astra-sm start ) &' >> $RC; "
            "    echo 'exit 0' >> $RC; "
            "    echo \"[$(date)] rc.local fallback: written\" >> $LOG; "
            "  else "
            "    echo \"[$(date)] rc.local fallback: already present\" >> $LOG; "
            "  fi; "
            "fi; "
            "echo \"[$(date)] boot registration done\" >> $LOG; "
            "exit 0; "
        ) % BOOT_LOG_FILE

    # -----------------
    # UPDATE (yellow)
    # -----------------
    def runUpdate(self):
        cmd = 'wget -q "--no-check-certificate" https://raw.githubusercontent.com/ciefp/CiefpSettingsT2miAbertis/main/installer.sh -O - | /bin/sh'
        self.runCommandAsync(cmd, done_cb=self._updateDone, status_text="Updating plugin...")

    def _updateDone(self, retval):
        self["status"].setText("Update complete." if retval == 0 else "Update failed (code %d)." % retval)

    # -----------------
    # INSTALL (green)
    # -----------------
    def startInstallation(self):
        arch = self._get_architecture()
        if arch is None:
            self["status"].setText("Unsupported architecture: %s" % platform.machine())
            return

        self._install_start_time = time.time()
        self._copy_attempt = 0
        self._libaio_version = None
        self._runtime_ok = None

        # ARM64: bundled files + runtime dependency (libaio.so.1) check
        if arch == "arm64":
            self._astra_preinstalled = os.path.exists("/usr/bin/astra")
            self["info"].setText("Checking runtime dependency (libaio.so.1)...")
            self._write_log("ARM64: checking libaio.so.1")
            self.runCommandAsync(
                self._libaio_present_cmd(),
                done_cb=self._arm64LibaioCheckDone,
                status_text="Checking libaio..."
            )
            return

        # ARM / MIPS (OE 2.0): keep original opkg logic
        self._astra_preinstalled = None
        self["info"].setText("Checking if Astra-SM is already installed...")
        self.runCommandAsync(
            "opkg list-installed 2>/dev/null | grep -qi '^astra-sm '",
            done_cb=self._astraCheckDone,
            status_text="Checking Astra-SM..."
        )

    def _astraCheckDone(self, retval):
        if retval == 0:
            self._astra_preinstalled = True
            self["info"].setText("Astra-SM already installed. Proceeding...")
            self._write_log("Astra-SM already installed -> skipping opkg install")
            self._astraInstalledStopForCopy(0)
            return

        self._astra_preinstalled = False
        self["info"].setText("Installing Astra-SM (opkg)...")
        self._write_log("Astra-SM not installed -> running: opkg install astra-sm")
        self.runCommandAsync(
            "opkg install astra-sm",
            done_cb=self._astraInstalledStopForCopy,
            status_text="Installing Astra-SM (opkg)..."
        )

    def _astraInstalledStopForCopy(self, retval):
        self["info"].setText("Stopping Astra-SM to copy files safely...")
        self.runCommandAsync(self._stop_astra_cmd(), done_cb=self._copyPluginFiles, status_text="Stopping Astra-SM...")

    # -------------------------
    # ARM64 runtime dependency (libaio.so.1)
    # -------------------------
    def _libaio_present_cmd(self):
        return (
            "if ldconfig -p 2>/dev/null | grep -q 'libaio.so.1'; then exit 0; fi; "
            "for p in /usr/lib/libaio.so.1 /lib/libaio.so.1 "
            "/usr/lib64/libaio.so.1 /lib64/libaio.so.1 "
            "/usr/lib/aarch64-linux-gnu/libaio.so.1; do "
            "  if [ -e \"$p\" ]; then exit 0; fi; "
            "done; "
            "exit 1; "
        )

    def _install_libaio_cmd(self):
        return (
            "opkg update >/dev/null 2>&1; "
            "for pkg in libaio1 libaio; do "
            "  opkg install $pkg >/dev/null 2>&1; "
            "  if ldconfig -p 2>/dev/null | grep -q 'libaio.so.1'; then exit 0; fi; "
            "  for p in /usr/lib/libaio.so.1 /lib/libaio.so.1 "
            "  /usr/lib64/libaio.so.1 /lib64/libaio.so.1 "
            "  /usr/lib/aarch64-linux-gnu/libaio.so.1; do "
            "    if [ -e \"$p\" ]; then exit 0; fi; "
            "  done; "
            "done; "
            "exit 1; "
        )

    def _arm64LibaioCheckDone(self, retval):
        if retval == 0:
            self._write_log("ARM64: libaio.so.1 present -> using bundled files")
            self["info"].setText("libaio.so.1 present. Using bundled AArch64 files...")
            self.runCommandAsync(
                self._libaio_version_cmd(),
                done_cb=self._arm64LibaioVersionDone,
                status_text="Reading libaio1 version..."
            )
            return

        self._write_log("ARM64: libaio.so.1 missing -> opkg install libaio1")
        self["info"].setText("Runtime dependency missing. Installing libaio1 (opkg)...")
        self.runCommandAsync(
            self._install_libaio_cmd(),
            done_cb=self._arm64LibaioInstallDone,
            status_text="Installing libaio1..."
        )

    def _arm64LibaioVersionDone(self, retval):
        self._libaio_version = "present" if retval == 0 else "present (version unknown)"
        self._astraInstalledStopForCopy(0)

    def _arm64LibaioInstallDone(self, retval):
        if retval == 0:
            self._write_log("ARM64: libaio1 installed OK")
            self["info"].setText("libaio1 installed. Copying bundled AArch64 files...")
            self._libaio_version = "installed via opkg"
            self._astraInstalledStopForCopy(0)
            return

        self._write_log("ARM64: libaio1 install FAILED")
        self["status"].setText("ERROR: libaio.so.1 missing and could not be installed.")
        self["info"].setText(
            "Astra-SM cannot start!\n\n"
            "Required library libaio.so.1 is missing.\n"
            "Automatic installation (opkg install libaio1) failed.\n\n"
            "Please install manually via telnet/SSH:\n"
            "  opkg update\n"
            "  opkg install libaio1\n\n"
            "Then press GREEN again to retry installation."
        )
        self.session.open(
            MessageBox,
            "Missing dependency: libaio.so.1\n\n"
            "Astra-SM will NOT start without it.\n\n"
            "Run in telnet/SSH:\n"
            "  opkg update && opkg install libaio1\n\n"
            "Then press GREEN to retry.",
            MessageBox.TYPE_ERROR
        )

    def _copyPluginFiles(self, retval):
        self._copy_attempt += 1
        try:
            self["info"].setText("Copying configuration files... (attempt %d/%d)" % (self._copy_attempt, self._max_copy_attempts))
            self["status"].setText("Copying files...")

            # Provera slobodnog prostora pre kopiranja
            free_kb = self._get_free_kb("/")
            if free_kb is not None and free_kb < MIN_FREE_KB:
                raise Exception("Not enough free space on / (%d KB free, need at least %d KB)" % (free_kb, MIN_FREE_KB))

            # Create necessary directories
            for d in ["/etc/astra", "/etc/astra/scripts", "/etc/tuxbox/config", "/etc/tuxbox/config/oscam-emu", "/usr/bin", "/etc/init.d"]:
                os.makedirs(d, exist_ok=True)

            data_dir = resolveFilename(SCOPE_PLUGINS, "Extensions/CiefpSettingsT2miAbertis/data/")
            arch = self._get_architecture()

            # Copy common config files from data folder
            shutil.copy2(os.path.join(data_dir, "sysctl.conf"), "/etc/sysctl.conf")
            shutil.copy2(os.path.join(data_dir, "astra.conf"), "/etc/astra/astra.conf")

            # Copy architecture-specific files
            if arch == "arm64":
                self._write_log("Installing for ARM64 architecture (bundled files)")
                arm64_dir = os.path.join(data_dir, "arm64")

                self.safe_copy_executable(os.path.join(arm64_dir, "abertis"), "/etc/astra/scripts/abertis", mode=0o755)

                astra_sm_src = os.path.join(arm64_dir, "astra-sm")
                if os.path.exists(astra_sm_src):
                    self.safe_copy_executable(astra_sm_src, "/etc/init.d/astra-sm", mode=0o755)
                    self._write_log("Copied astra-sm init script to /etc/init.d/")
                else:
                    self._write_log("Warning: astra-sm not found in arm64 folder")

                for binary in ["astra", "t2mi_decap"]:
                    src = os.path.join(arm64_dir, binary)
                    if os.path.exists(src):
                        self.safe_copy_executable(src, "/usr/bin/%s" % binary, mode=0o755)
                        self._write_log("Copied %s to /usr/bin/" % binary)
                    else:
                        self._write_log("Warning: %s not found in arm64 folder" % binary)

                sp = os.path.join(arm64_dir, "spammer")
                if os.path.exists(sp):
                    self.safe_copy_executable(sp, "/usr/bin/spammer", mode=0o755)
                    self._write_log("Copied spammer to /usr/bin/")
                else:
                    self._write_log("spammer not present in arm64 folder (optional)")

            elif arch == "arm":
                arm_dir = os.path.join(data_dir, "arm")
                self.safe_copy_executable(os.path.join(arm_dir, "abertis"), "/etc/astra/scripts/abertis", mode=0o755)
                if os.path.exists(os.path.join(arm_dir, "astra-sm")):
                    self.safe_copy_executable(os.path.join(arm_dir, "astra-sm"), "/etc/init.d/astra-sm", mode=0o755)

            elif arch == "mips":
                mips_dir = os.path.join(data_dir, "mips")
                self.safe_copy_executable(os.path.join(mips_dir, "abertis"), "/etc/astra/scripts/abertis", mode=0o755)
                if os.path.exists(os.path.join(mips_dir, "astra-sm")):
                    self.safe_copy_executable(os.path.join(mips_dir, "astra-sm"), "/etc/init.d/astra-sm", mode=0o755)

            src_softcam = os.path.join(data_dir, "SoftCam.Key")
            shutil.copy2(src_softcam, "/etc/tuxbox/config/softcam.key")
            shutil.copy2(src_softcam, "/etc/tuxbox/config/oscam-emu/softcam.key")

        except Exception as e:
            if self._copy_attempt < self._max_copy_attempts:
                self._write_log("Copy failed on attempt %d: %s -> retry in 30s" % (self._copy_attempt, str(e)))
                self["status"].setText("Copy failed: %s. Retrying in 30s..." % str(e))
                self["info"].setText("Waiting 30 seconds then retry copy (attempt %d/%d)..." % (self._copy_attempt + 1, self._max_copy_attempts))
                try:
                    self._retry_timer.start(30000, True)
                except Exception:
                    self._retry_timer.start(30000, 1)
                return

            self._write_log("Copy failed final: %s" % str(e))
            self["status"].setText("Copy error: %s" % str(e))
            self.runCommandAsync(self._start_astra_cmd(), status_text="Starting Astra-SM...")
            return

        self["info"].setText("Starting Astra-SM...")
        self.runCommandAsync(self._start_astra_cmd(), done_cb=self._afterStartVerify, status_text="Starting Astra-SM...")

    def _retryCopyNow(self):
        self["status"].setText("Retrying copy...")
        self.runCommandAsync(self._stop_astra_cmd(), done_cb=self._copyPluginFiles, status_text="Stopping Astra-SM (retry)...")

    def _afterStartVerify(self, retval):
        self["info"].setText("Verifying Astra-SM runtime (pgrep + port 9999)...")
        self["status"].setText("Verifying Astra-SM...")
        self.runCommandAsync(
            self._verify_astra_cmd(),
            done_cb=self._registerBootStart,
            status_text="Verifying Astra-SM..."
        )

    def _registerBootStart(self, verify_retval):
        self._runtime_ok = (verify_retval == 0)
        self["info"].setText("Registering Astra-SM for automatic startup on boot...")
        self["status"].setText("Registering boot startup...")
        self._write_log("Registering Astra-SM for boot startup (runtime_ok=%s)" % self._runtime_ok)
        self.runCommandAsync(
            self._enable_astra_boot_cmd(),
            done_cb=self._installFinish,
            status_text="Registering boot startup..."
        )

    def _installFinish(self, retval):
        time_string = self._format_elapsed(self._install_start_time)

        attempt_info = "SUCCESS on first attempt" if self._copy_attempt == 1 else "SUCCESS after retry (attempt %d)" % self._copy_attempt
        image_ver = self._get_image_version()
        arch = self._get_architecture()

        if arch == "arm64":
            libaio_txt = self._libaio_version or "verified"
            astra_info = "bundled AArch64 Astra-SM files copied (libaio1 %s)" % libaio_txt
        elif self._astra_preinstalled:
            astra_info = "astra-sm preinstalled (opkg check)"
        else:
            astra_info = "astra-sm installed via opkg"

        runtime_ok = getattr(self, "_runtime_ok", (retval == 0))
        if runtime_ok:
            runtime_txt = "Astra-SM running (PID active, port 9999 listening)"
        else:
            runtime_txt = "WARNING: Astra-SM not detected on port 9999"

        boot_txt = "Boot startup registered (systemctl/rc.local/rcN.d)"

        self._write_log("%s | Time: %s | %s | Architecture: %s | Image: %s | Runtime: %s | Boot: registered"
                        % (attempt_info, time_string, astra_info, arch, image_ver, runtime_txt))

        if runtime_ok:
            self["status"].setText("Install done in %s. Press BLUE for Motor Settings." % time_string)
            self["info"].setText(
                "Installation successful!\n\n"
                "%s\n"
                "Time: %s\n"
                "%s\n"
                "Architecture: %s\n"
                "%s\n"
                "%s\n\n"
                "Astra-SM will auto-start on next reboot.\n\n"
                "Next step:\n"
                "- Press BLUE (Motor Settings)\n\n"
                "Image: %s" % (attempt_info, time_string, astra_info, arch, runtime_txt, boot_txt, image_ver)
            )
            self.session.open(
                MessageBox,
                "Files copied, Astra-SM running, boot startup registered.\n\n"
                "%s\nTime: %s\nArchitecture: %s\n\n"
                "Astra-SM will auto-start after reboot.\n\n"
                "Press BLUE for Motor Settings." % (attempt_info, time_string, arch),
                MessageBox.TYPE_INFO
            )
        else:
            self["status"].setText("Install finished, but Astra-SM not running!")
            self["info"].setText(
                "Installation finished, but Astra-SM is NOT running!\n\n"
                "%s\n"
                "Time: %s\n"
                "%s\n"
                "Architecture: %s\n\n"
                "Check manually:\n"
                "  systemctl status astra-sm\n"
                "  netstat -ltnp | grep 9999\n"
                "  cat %s\n"
                "  cat %s\n\n"
                "Image: %s" % (attempt_info, time_string, astra_info, arch, LOG_FILE, BOOT_LOG_FILE, image_ver)
            )
            self.session.open(
                MessageBox,
                "Installation finished, but Astra-SM did not start properly.\n\n"
                "Files were copied, but port 9999 is not listening.\n\n"
                "Check in telnet/SSH:\n"
                "  systemctl status astra-sm\n"
                "  cat %s\n"
                "  cat %s" % (LOG_FILE, BOOT_LOG_FILE),
                MessageBox.TYPE_WARNING
            )

    # -------------------------
    # MOTOR SETTINGS (blue)
    # -------------------------
    def _pick_latest_motor_zip(self, items):
        best_url = None
        best_dt = None
        for it in items:
            name = it.get("name", "")
            m = MOTOR_ZIP_PATTERN.match(name)
            if not m:
                continue

            date_str = m.group(1)
            try:
                dt = datetime.strptime(date_str, "%d.%m.%Y")
            except Exception:
                dt = None

            url = it.get("download_url")
            if not url:
                continue

            if best_url is None:
                best_url, best_dt = url, dt
                continue

            if dt and best_dt:
                if dt > best_dt:
                    best_url, best_dt = url, dt
            elif dt and not best_dt:
                best_url, best_dt = url, dt

        return best_url, best_dt

    def getLatestMotorZipUrl(self):
        try:
            resp = urlopen(GITHUB_ZIPPED_ROOT_API, timeout=20)
            items = json.loads(resp.read().decode("utf-8"))
            return self._pick_latest_motor_zip(items)
        except Exception as e:
            self["status"].setText("GitHub fetch error: %s" % str(e))
            self._write_log("GitHub fetch error (motor): %s" % str(e))
            return None, None

    def installMotorSettings(self):
        self["status"].setText("Checking latest Motor Settings ZIP...")
        zip_url, zip_dt = self.getLatestMotorZipUrl()
        if not zip_url:
            self["status"].setText("No matching motor ZIP found on GitHub.")
            return

        shown_ver = zip_dt.strftime("%d.%m.%Y") if zip_dt else "unknown"
        self._last_motor_version = shown_ver
        self._write_log("Motor Settings: selected version %s | %s" % (shown_ver, zip_url))

        self["info"].setText("Installing Motor Settings...\n\nFound version: %s\nSource:\n%s" % (shown_ver, zip_url))

        cmd = (
            "opkg install unzip >/dev/null 2>&1; "
            "rm -rf /tmp/ciefp_motor /tmp/ciefp_motor.zip; "
            "mkdir -p /tmp/ciefp_motor; "
            "wget -O /tmp/ciefp_motor.zip \"%s\" >/dev/null 2>&1; "
            "unzip -o /tmp/ciefp_motor.zip -d /tmp/ciefp_motor >/dev/null 2>&1; "
            "cp -rf /tmp/ciefp_motor/*/* /etc/enigma2/ >/dev/null 2>&1; "
            "if [ -f /tmp/ciefp_motor/*/satellites.xml ]; then "
            "  mkdir -p /etc/tuxbox/; "
            "  cp -f /tmp/ciefp_motor/*/satellites.xml /etc/tuxbox/ >/dev/null 2>&1; "
            "fi; "
            "sync; "
            "rm -rf /tmp/ciefp_motor /tmp/ciefp_motor.zip; "
        ) % zip_url

        self.runCommandAsync(cmd, done_cb=self._motorSettingsDone, status_text="Installing Motor Settings...")

    def _motorSettingsDone(self, retval):
        if retval != 0:
            self["status"].setText("Motor Settings install failed (code %d)." % retval)
            self._write_log("Motor Settings install failed (code %d)" % retval)
            return

        try:
            db = eDVBDB.getInstance()
            db.reloadServicelist()
            db.reloadBouquets()
            self["status"].setText("Motor Settings installed & reloaded successfully.")
            self._write_log("Motor Settings installed OK | version %s" % (self._last_motor_version or "unknown"))
        except Exception as e:
            self["status"].setText("Installed, but reload failed: %s" % str(e))
            self._write_log("Motor Settings reload failed: %s" % str(e))

        self.session.openWithCallback(
            self._motorRestartCallback,
            MessageBox,
            "Motor Settings installed (version %s).\n\n"
            "Do you want to restart the GUI now?\n\n"
            "Recommended if bouquets are not visible immediately." % (self._last_motor_version or "unknown"),
            MessageBox.TYPE_YESNO
        )

    def _motorRestartCallback(self, result):
        if not result:
            return
        self._write_log("User requested GUI restart after Motor Settings")
        try:
            from Screens.Standby import TryQuitMainloop
            self.session.open(TryQuitMainloop, 3)
        except Exception as e:
            self._write_log("Restart GUI failed: %s" % str(e))
            self["status"].setText("Restart failed: %s" % str(e))

    def exitPlugin(self):
        self.close()


def _sessionStart(session, **kwargs):
    """Safety net: start Astra-SM on E2 startup if not already running."""
    try:
        # Ako astra već radi, ništa ne diramo
        r = subprocess.call("pgrep -x astra >/dev/null 2>&1", shell=True)
        if r == 0:
            return
        # Ako init skripta postoji, pokreni je
        if os.path.exists("/etc/init.d/astra-sm"):
            subprocess.call(
                "sleep 5; /etc/init.d/astra-sm start >>%s 2>&1 &" % BOOT_LOG_FILE,
                shell=True
            )
    except Exception:
        pass


def Plugins(**kwargs):
    return [
        PluginDescriptor(
            name=PLUGIN_NAME,
            description="Installer for T2MI Abertis configuration (Version %s)" % PLUGIN_VERSION,
            where=[PluginDescriptor.WHERE_PLUGINMENU, PluginDescriptor.WHERE_EXTENSIONSMENU],
            icon=ICON_PATH,
            fnc=lambda session, **kwargs: session.open(CiefpSettingsT2miAbertis)
        ),
        PluginDescriptor(
            name="Astra-SM autostart",
            description="Start Astra-SM on E2 boot if not already running",
            where=PluginDescriptor.WHERE_SESSIONSTART,
            fnc=_sessionStart
        )
    ]