import importlib.util
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock, patch

import main

CONFIG = """"InstallConfigStore"
{
\t"Software"
\t{
\t\t"Valve"
\t\t{
\t\t\t"Steam"
\t\t\t{
\t\t\t\t"ShaderCacheManager"
\t\t\t\t{
\t\t\t\t\t"CurrentBucketGPU"\t\t"NAVI23;NAVI23;AMD RADV NAVI23"
\t\t\t\t}
\t\t\t\t"Other"\t\t"kept"
\t\t\t}
\t\t}
\t}
}
"""


def load_script(home):
    script = next(content for path, content, _ in main.shader_files(home) if path.suffix == ".py")
    path = home / "egpu_shader_swap.py"
    path.write_text(script)
    spec = importlib.util.spec_from_file_location("egpu_shader_swap", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ShaderSwapTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.home = Path(folder.name)
        self.swap = load_script(self.home)
        steam = self.home / ".local/share/Steam"
        self.steamapps = steam / "steamapps"
        (self.steamapps / "shadercache/1243830").mkdir(parents=True)
        (self.steamapps / "shadercache/1243830/fozpipelinesv6").write_text("built on RX 6600")
        self.config = steam / "config/config.vdf"
        self.config.parent.mkdir(parents=True)
        self.config.write_text(CONFIG)
        self.pci = self.home / "pci"
        self.pci.mkdir()
        pci_ids = self.home / "pci.ids"
        pci_ids.write_text(
            "1002  Advanced Micro Devices, Inc. [AMD/ATI]\n"
            "# Used in the Steam Deck OLED\n"
            "\t150e  Strix [Radeon 880M / 890M]\n"
            "\t73ff  Navi 23 [Radeon RX 6600/6600 XT/6600M]\n"
            "\t\t1da2 e448  Radeon RX 6600\n"
            "\t7550  Navi 48 [Radeon RX 9070/9070 XT/9070 GRE]\n"
            "10de  NVIDIA Corporation\n"
            "\t73ff  Navi 99 not AMD\n"
        )
        for name, value in (("STEAM", steam), ("STATE", self.home / "state"), ("PCI_DEVICES", self.pci),
                            ("PCI_IDS", pci_ids)):
            patcher = patch.object(self.swap, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        runtime = patch.dict(os.environ, {"XDG_RUNTIME_DIR": str(self.home)})
        runtime.start()
        self.addCleanup(runtime.stop)
        igpu = self.pci / "0000:64:00.0"
        igpu.mkdir()
        (igpu / "class").write_text("0x038000\n")
        (igpu / "vendor").write_text("0x1002\n")
        (igpu / "device").write_text("0x150e\n")
        self.running = patch.object(self.swap, "steam_running", return_value=False)
        self.running.start()
        self.addCleanup(self.running.stop)

    def set_egpu(self, ready):
        device = self.pci / "0000:05:00.0"
        device.mkdir(exist_ok=True)
        (device / "vendor").write_text("0x1002\n")
        (device / "device").write_text("0x73ff\n")
        (device / "class").write_text("0x030000\n")
        driver = device / "driver"
        if driver.is_symlink():
            driver.unlink()
        card = device / "drm/card1"
        if ready:
            (self.pci / "amdgpu").mkdir(exist_ok=True)
            driver.symlink_to(self.pci / "amdgpu")
            card.mkdir(parents=True, exist_ok=True)
        elif card.exists():
            card.rmdir()

    def cache_link(self):
        return os.readlink(self.steamapps / "shadercache")

    def test_first_start_on_igpu_files_existing_cache_under_the_egpu_it_was_built_on(self):
        self.set_egpu(ready=False)
        self.swap.swap()
        self.assertEqual(self.cache_link(), "shadercache.igpu")
        self.assertEqual((self.steamapps / "shadercache.egpu-73ff/1243830/fozpipelinesv6").read_text(), "built on RX 6600")
        self.assertEqual(list((self.steamapps / "shadercache.igpu").iterdir()), [])
        # No saved iGPU bucket yet: config stays, and Steam processes shaders for the iGPU once.
        self.assertEqual(self.config.read_text(), CONFIG)

    def test_switching_back_and_forth_keeps_each_gpus_bucket(self):
        self.set_egpu(ready=True)
        self.swap.swap()
        self.assertEqual(self.cache_link(), "shadercache.egpu-73ff")
        self.set_egpu(ready=False)
        self.swap.swap()
        igpu_config = CONFIG.replace("NAVI23;NAVI23;AMD RADV NAVI23", "GFX1150")
        self.config.write_text(igpu_config)  # Steam rebuilt its bucket for the iGPU
        self.set_egpu(ready=True)
        self.swap.swap()
        self.assertEqual(self.cache_link(), "shadercache.egpu-73ff")
        self.assertEqual(self.config.read_text(), CONFIG)
        self.assertIn('"Other"\t\t"kept"', self.config.read_text())
        self.set_egpu(ready=False)
        self.swap.swap()
        self.assertEqual(self.config.read_text(), igpu_config)
        self.assertEqual(self.config.with_name("config.vdf.egpu-bak").read_text(), CONFIG)

    def test_pins_steam_to_the_session_gpu(self):
        environment = self.home / "egpu-helper-environment"
        self.set_egpu(ready=True)
        self.swap.swap()
        self.assertEqual(environment.read_text(), "DRI_PRIME=pci-0000_05_00_0\n")
        self.set_egpu(ready=False)
        self.swap.swap()
        self.assertEqual(environment.read_text(), "DRI_PRIME=pci-0000_64_00_0\n")

    def test_custom_symlink_is_left_alone(self):
        (self.steamapps / "shadercache/1243830/fozpipelinesv6").unlink()
        (self.steamapps / "shadercache/1243830").rmdir()
        (self.steamapps / "shadercache").rmdir()
        (self.steamapps / "shadercache").symlink_to("/mnt/fast/shadercache")
        self.swap.swap()
        self.assertEqual(self.cache_link(), "/mnt/fast/shadercache")

    def test_does_nothing_while_steam_runs(self):
        with patch.object(self.swap, "steam_running", return_value=True):
            self.swap.swap()
        self.assertFalse((self.steamapps / "shadercache").is_symlink())
        self.assertFalse((self.home / "state/active").exists())

    def test_restore_turns_active_cache_back_into_a_folder(self):
        self.set_egpu(ready=True)
        self.swap.swap()
        self.swap.restore()
        cache = self.steamapps / "shadercache"
        self.assertFalse(cache.is_symlink())
        self.assertEqual((cache / "1243830/fozpipelinesv6").read_text(), "built on RX 6600")


class ShaderTogglePluginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.plugin = main.Plugin()
        self.plugin._home = Path(folder.name)
        self.command = patch.object(main, "systemctl", new=AsyncMock(return_value=""))
        self.command_mock = self.command.start()
        self.addCleanup(patch.stopall)

    async def test_toggle_writes_and_removes_the_session_dropin_without_restarting(self):
        status = await self.plugin.set_shader_swap(True)
        self.assertEqual(status, {"state": "current"})
        dropin = self.plugin._home / ".config/systemd/user/gamescope-session.service.d" / main.SHADER_DROPIN
        self.assertIn("ExecStartPre=-/usr/bin/timeout 3 /usr/bin/python3", dropin.read_text())
        steam = self.plugin._home / ".config/systemd/user/steam-launcher.service.d" / main.STEAM_DROPIN
        self.assertIn("EnvironmentFile=-%t/egpu-helper-environment", steam.read_text())
        script = (self.plugin._home / ".local/bin/egpu-shader-swap.py").read_text()
        self.assertIn('"73ff,73bf,7550"', script)
        status = await self.plugin.set_shader_swap(False)
        self.assertEqual(status, {"state": "missing"})
        calls = [call.args for call in self.command_mock.await_args_list]
        self.assertEqual(calls, [("daemon-reload",), ("daemon-reload",)])

    async def test_load_adds_a_file_that_an_update_introduced(self):
        await self.plugin.set_shader_swap(True)
        steam = self.plugin._home / ".config/systemd/user/steam-launcher.service.d" / main.STEAM_DROPIN
        steam.unlink()
        await self.plugin._main()
        await self.plugin._unload()
        self.assertEqual(await self.plugin.get_shader_status(), {"state": "current"})

class ShaderManageTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.plugin = main.Plugin()
        self.plugin._home = home = Path(folder.name)
        steamapps = home / ".local/share/Steam/steamapps"
        self.steamapps = steamapps
        for profile, appid, size in (("egpu-73ff", "1243830", 3000), ("igpu", "1243830", 1000), ("egpu-73ff", "589360", 500)):
            game = steamapps / f"shadercache.{profile}" / appid / "fozpipelinesv6"
            game.mkdir(parents=True)
            (game / "steamapps.foz").write_bytes(b"x" * size)
        (steamapps / "shadercache").symlink_to("shadercache.egpu-73ff")
        (steamapps / "appmanifest_1243830.acf").write_text('"AppState"\n{\n\t"appid"\t\t"1243830"\n\t"name"\t\t"Cyberpunk 2077"\n}\n')
        state = home / ".local/share/egpu-helper/shaders"
        state.mkdir(parents=True)
        (state / "active").write_text("egpu-73ff\n")

    async def test_info_lists_sizes_per_gpu_and_game(self):
        info = await self.plugin.get_shader_info()
        self.assertEqual(info["active"], "egpu-73ff")
        self.assertEqual([(p["id"], p["bytes"]) for p in info["profiles"]], [("egpu-73ff", 3500), ("igpu", 1000)])
        self.assertEqual(info["profiles"][1]["label"], "Built-in GPU")
        self.assertEqual(info["games"][0], {"appid": "1243830", "name": "Cyberpunk 2077", "last_played": None,
                                            "removed": False, "installed": True, "sizes": {"egpu-73ff": 3000, "igpu": 1000}})
        self.assertEqual(info["games"][1]["name"], "App 589360")
        self.assertFalse(info["games"][1]["installed"])

    async def test_delete_uninstalled_removes_the_active_copy_too(self):
        self.assertEqual(await self.plugin.delete_uninstalled_shaders("589360"), {"freed": 500})
        self.assertFalse((self.steamapps / "shadercache.egpu-73ff/589360").exists())

    async def test_delete_uninstalled_refuses_installed_games_shortcuts_and_paths(self):
        self.add_shortcut_caches(app3604705278=3)
        for appid, error in (("1243830", RuntimeError), ("3604705278", RuntimeError), ("../igpu", ValueError), ("", ValueError)):
            with self.subTest(appid=appid), self.assertRaises(error):
                await self.plugin.delete_uninstalled_shaders(appid)
        self.assertTrue((self.steamapps / "shadercache.egpu-73ff/1243830").is_dir())
        self.assertTrue((self.steamapps / "shadercache.egpu-73ff/3604705278").is_dir())

    def write_last_played(self, **days_ago):
        now = int(time.time())
        apps = "".join(f'\t"{appid.removeprefix("app")}"\n\t{{\n\t\t"LastPlayed"\t\t"{now - days * 86400}"\n\t}}\n'
                       for appid, days in days_ago.items())
        config = self.plugin._home / ".local/share/Steam/userdata/42/config/localconfig.vdf"
        config.parent.mkdir(parents=True)
        config.write_text(f'"UserLocalConfigStore"\n{{\n"apps"\n{{\n{apps}}}\n}}\n')

    async def test_last_played_is_read_past_nested_blocks(self):
        text = r'''"apps" { "10" { "cloud" { "last_sync_state" "synchronized" } "LastPlayed" "111" }
            "20" { "note" "a \" } b" } "30" { "LastPlayed" "333" "autocloud" { "LastPlayed" "9" } } }'''
        self.assertEqual(list(main.vdf_last_played(text)), [("10", 111), ("30", 333)])

    async def test_info_reports_when_steam_last_ran_each_game(self):
        self.write_last_played(app1243830=3)
        games = {game["appid"]: game for game in (await self.plugin.get_shader_info())["games"]}
        self.assertAlmostEqual(games["1243830"]["last_played"], time.time() - 3 * 86400, delta=60)
        self.assertIsNone(games["589360"]["last_played"])

    async def test_delete_stale_removes_every_copy_of_games_not_played_recently(self):
        self.write_last_played(app1243830=8, app589360=6)
        self.assertEqual(await self.plugin.delete_stale_shaders(7), {"freed": 4000})
        self.assertFalse((self.steamapps / "shadercache.egpu-73ff/1243830").exists())
        self.assertFalse((self.steamapps / "shadercache.igpu/1243830").exists())
        self.assertTrue((self.steamapps / "shadercache.egpu-73ff/589360").is_dir())

    async def test_delete_stale_keeps_games_without_a_last_played_time(self):
        self.assertEqual(await self.plugin.delete_stale_shaders(1), {"freed": 0})
        self.assertTrue((self.steamapps / "shadercache.igpu/1243830").is_dir())

    def add_shortcut_caches(self, **days_ago):
        """Shortcuts in a binary shortcuts.vdf (None: never played), each with a 100-byte cache."""
        now = int(time.time())
        entries = b""
        for index, (appid, days) in enumerate(days_ago.items()):
            stamp = 0 if days is None else now - days * 86400
            entries += (f"\x00{index}\x00".encode() + b"\x02appid\x00" + int(appid[3:]).to_bytes(4, "little")
                        + b"\x01AppName\x00Game " + appid[3:].encode() + b"\x00"
                        + b"\x02LastPlayTime\x00" + stamp.to_bytes(4, "little") + b"\x08")
        config = self.plugin._home / ".local/share/Steam/userdata/42/config/shortcuts.vdf"
        config.parent.mkdir(parents=True, exist_ok=True)
        config.write_bytes(b"\x00shortcuts\x00" + entries + b"\x08\x08")
        for appid in [*days_ago, "app4248032209"]:
            game = self.steamapps / "shadercache.egpu-73ff" / appid[3:]
            game.mkdir()
            (game / "cache").write_bytes(b"x" * 100)

    async def test_shortcuts_get_their_name_and_last_play_time(self):
        self.add_shortcut_caches(app3604705278=3)
        games = {game["appid"]: game for game in (await self.plugin.get_shader_info())["games"]}
        self.assertEqual(games["3604705278"]["name"], "Game 3604705278")
        self.assertAlmostEqual(games["3604705278"]["last_played"], time.time() - 3 * 86400, delta=60)
        self.assertFalse(games["3604705278"]["removed"])
        self.assertTrue(games["4248032209"]["removed"])

    async def test_delete_stale_cleans_old_and_removed_shortcuts(self):
        self.add_shortcut_caches(app3604705278=8, app3073301108=None, app3337928718=1)
        self.assertEqual(await self.plugin.delete_stale_shaders(7), {"freed": 200})
        cache = self.steamapps / "shadercache.egpu-73ff"
        self.assertFalse((cache / "3604705278").exists())
        self.assertFalse((cache / "4248032209").exists())
        self.assertTrue((cache / "3073301108").is_dir())
        self.assertTrue((cache / "3337928718").is_dir())

    async def test_delete_stale_rejects_bad_days(self):
        for days in (0, -7, "7", 7.5, True):
            with self.subTest(days=days), self.assertRaises(ValueError):
                await self.plugin.delete_stale_shaders(days)

    async def test_delete_removes_only_inactive_copies(self):
        result = await self.plugin.delete_inactive_shaders("1243830")
        self.assertEqual(result, {"freed": 1000})
        self.assertFalse((self.steamapps / "shadercache.igpu/1243830").exists())
        self.assertTrue((self.steamapps / "shadercache.egpu-73ff/1243830").is_dir())

    async def test_delete_rejects_paths(self):
        for appid in ("../igpu", "", "1243830/fozpipelinesv6"):
            with self.subTest(appid=appid), self.assertRaises(ValueError):
                await self.plugin.delete_inactive_shaders(appid)

    async def test_symlink_not_active_file_decides_what_is_in_use(self):
        (self.plugin._home / ".local/share/egpu-helper/shaders/active").write_text("igpu\n")
        info = await self.plugin.get_shader_info()
        self.assertEqual(info["active"], "egpu-73ff")
        await self.plugin.delete_inactive_shaders("1243830")
        self.assertTrue((self.steamapps / "shadercache.egpu-73ff/1243830").is_dir())
        self.assertFalse((self.steamapps / "shadercache.igpu/1243830").exists())

    async def test_delete_does_nothing_without_a_managed_symlink(self):
        (self.steamapps / "shadercache").unlink()
        self.assertEqual(await self.plugin.delete_inactive_shaders("1243830"), {"freed": 0})
        self.assertTrue((self.steamapps / "shadercache.igpu/1243830").is_dir())
