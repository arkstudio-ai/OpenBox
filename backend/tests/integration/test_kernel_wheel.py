"""Exercise the public kernel assembly and legacy imports from an installed wheel."""
import subprocess
import sys
import sysconfig
from importlib import import_module
from pathlib import Path
from unittest.mock import patch


def test_installed_wheel_can_assemble_the_kernel(tmp_path):
    source = Path(__file__).resolve().parents[2]
    dist = tmp_path / "dist"
    installed = tmp_path / "installed"
    subprocess.run(["uv", "build", "--wheel", "--no-sources", "--out-dir", dist, source], check=True)
    wheel, = dist.glob("*.whl")
    subprocess.run(["uv", "pip", "install", "--no-deps", "--no-index", "--python", sys.executable,
                    "--target", installed, wheel], check=True)
    # Dependencies remain available from the test environment. -I -S excludes
    # both the checkout and editable .pth files from the child's import path.
    subprocess.run([sys.executable, "-I", "-S", "-B", Path(__file__).resolve(), installed,
                    sysconfig.get_path("purelib"), sysconfig.get_path("platlib")], cwd=tmp_path, check=True)


def _verify_install(installed):
    import kernel_plugins
    from agent.extensions import install
    from skill.skill_tool import _host_bundle_note
    from tool.framework.registry import get_tool, register_builtin_tools

    assert Path(kernel_plugins.__file__).resolve().is_relative_to(installed)
    registry = kernel_plugins.verify(kernel_plugins.production_extensions())
    install(registry)
    register_builtin_tools(load_custom=False)
    for name in ("image_gen", "light_production_form", "desktop_takeover", "video_generate", "tasks.get"):
        assert get_tool(name) is not None, name

    alias_count = 0
    for package in ("agent", "tool", "session"):
        for old, target in import_module(package).LEGACY_MODULES.items():
            old_path = f"{package}.{old}"
            module = import_module(target)
            assert import_module(old_path) is module
            assert Path(module.__file__).resolve().is_relative_to(installed)
            marker = object()
            with patch(f"{old_path}._wheel_probe", marker, create=True):
                assert module._wheel_probe is marker
            alias_count += 1

    bundle = installed / ".openbox" / "skills" / "comfyui-h3"
    notes = _host_bundle_note("comfyui-h3", str(bundle))
    assert (bundle / "SKILL.md").read_text(encoding="utf-8").strip()
    for reference in ("prompt-writing.md", "api.md"):
        assert (bundle / "references" / reference).read_text(encoding="utf-8") in notes
    print(f"Verified {len(registry.plugins)} plugins and {alias_count} module aliases from the wheel")


if __name__ == "__main__":
    sys.path[:0] = list(dict.fromkeys(sys.argv[1:]))
    _verify_install(Path(sys.argv[1]).resolve())
