"""Exercise the public kernel assembly and canonical module imports from an installed wheel."""
import json
import shutil
import subprocess
import sys
import sysconfig
from importlib import import_module
from pathlib import Path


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
    from core.markdown import parse_frontmatter
    from skill.providers.host import inline_references
    from tool.framework.registry import get_tool, register_builtin_tools

    assert Path(kernel_plugins.__file__).resolve().is_relative_to(installed)
    registry = kernel_plugins.verify(kernel_plugins.production_extensions())
    install(registry)
    register_builtin_tools(load_custom=False)
    for name in ("image_gen", "light_production_form", "desktop_takeover", "video_generate", "tasks.get"):
        assert get_tool(name) is not None, name

    for name in ("tool.framework.tool", "tool.builtin.bash", "video.tools.production", "image.tools.generate"):
        assert Path(import_module(name).__file__).resolve().is_relative_to(installed), name

    bundle = installed / ".openbox" / "skills" / "minimax-h3"
    metadata, _body = parse_frontmatter((bundle / "SKILL.md").read_text(encoding="utf-8"))
    notes = inline_references(bundle, metadata)
    assert (bundle / "SKILL.md").read_text(encoding="utf-8").strip()
    for reference in ("prompt-writing.md", "comfyui-api.md"):
        assert (bundle / "references" / reference).read_text(encoding="utf-8") in notes
    from video.providers import comfyui

    shutil.rmtree(bundle)  # Remove only the temporary, isolated wheel installation's guide.
    for graph in (comfyui.WORKFLOW, comfyui.TURBO_WORKFLOW):
        assert graph.is_relative_to(installed / "video/providers")
        assert json.loads(graph.read_text(encoding="utf-8"))
    print(f"Verified {len(registry.plugins)} plugins from the wheel")


if __name__ == "__main__":
    sys.path[:0] = list(dict.fromkeys(sys.argv[1:]))
    _verify_install(Path(sys.argv[1]).resolve())
