"""The video skill's bundled scripts.

They carry craft that used to be enforced server-side — caption wrapping, the
STT comparison, the prompt rules. Moving them into the skill made them
editable by anyone who forks it, so they need to keep working on their own.
"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[2] / ".openbox/skills/video-production/scripts"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(f"_skill_{name}", SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_ass = _load("build_ass")
compare_transcript = _load("compare_transcript")
lint_prompt = _load("lint_prompt")


def test_every_bundled_script_exists_and_is_executable():
    expected = {
        "state.py",
        "split_script.py",
        "lint_prompt.py",
        "compare_transcript.py",
        "build_ass.py",
        "compose.sh",
        "extract_audio.sh",
        "extract_frames.sh",
    }
    present = {item.name for item in SCRIPTS.iterdir() if item.is_file()}

    assert expected <= present
    for name in expected:
        assert (SCRIPTS / name).stat().st_mode & 0o111, name


def test_shell_scripts_parse():
    for name in ("compose.sh", "extract_audio.sh", "extract_frames.sh"):
        subprocess.run(["bash", "-n", str(SCRIPTS / name)], check=True)


# ── caption rendering ───────────────────────────────────────────────────────

def test_unspaced_chinese_is_wrapped_before_libass():
    """libass breaks on whitespace, and a Chinese line has none to break on."""
    wrapped = build_ass.wrap_subtitle_text(
        "今天教你三招让你的短视频一次就出片不用反复重拍也不用买课",
        width=720,
        font_size=32,
        side_margin=40,
    )

    assert r"\N" in wrapped


def test_an_english_product_name_is_not_split_mid_word():
    wrapped = build_ass.wrap_subtitle_text(
        "这个功能叫做 SuperResolution 非常好用啊真的很好用你一定要试试看",
        width=480,
        font_size=32,
        side_margin=24,
    )

    assert "SuperResolution" in wrapped.replace(r"\N", "")
    for line in wrapped.split(r"\N"):
        assert not line.endswith("Super")


def test_escaping_keeps_line_break_tokens_but_drops_stray_backslashes():
    escaped = build_ass.ass_escape("第一行\\N第二行 C:\\path {brace}")

    assert escaped.count(r"\N") == 1
    assert r"\\N" not in escaped
    assert r"\{" in escaped and r"\}" in escaped


def test_timestamps_are_ass_formatted():
    assert build_ass.ass_timestamp(0) == "0:00:00.00"
    assert build_ass.ass_timestamp(5.2) == "0:00:05.20"
    assert build_ass.ass_timestamp(3661.5) == "1:01:01.50"


def test_document_lays_captions_end_to_end_and_adds_the_channel_once():
    document = build_ass.build_document(
        durations=[5.0, 4.0],
        captions=["第一句", "第二句"],
        channel_name="频道",
        width=720,
        height=1280,
    )

    assert "0:00:00.00,0:00:05.00" in document
    assert "0:00:05.00,0:00:09.00" in document
    assert document.count("Style: Channel") == 1
    assert "● 频道" in document


def test_empty_caption_leaves_a_silent_gap_without_shifting_later_shots():
    document = build_ass.build_document(
        durations=[3.0, 2.0],
        captions=["", "第二句"],
        channel_name="",
        width=720,
        height=1280,
    )

    assert "0:00:03.00,0:00:05.00" in document
    assert document.count("Dialogue: 0") == 1


# ── transcript comparison ───────────────────────────────────────────────────

def test_punctuation_and_fillers_never_count_against_a_take():
    result = compare_transcript.compare("今天，教你三招。", "嗯今天教你三招")

    assert result["similarity"] == 1.0
    assert result["verdict"] == "ok"


def test_a_single_character_swap_stays_suspect_despite_a_high_ratio():
    """出片 → 出花 keeps the ratio up and changes the meaning completely."""
    result = compare_transcript.compare("今天教你三招出片", "今天教你三招出花")

    assert result["similarity"] > 0.85
    assert result["verdict"] == "suspect"
    assert any("片→花" in note for note in result["notes"])


def test_a_dropped_phrase_is_reported():
    result = compare_transcript.compare("第一步先打开设置页面", "第一步先打开页面")

    assert result["verdict"] == "suspect"
    assert any("漏念" in note for note in result["notes"])


# ── prompt advice ───────────────────────────────────────────────────────────

def _lint(prompt: str, script: str = "今天教你三招", **kw):
    return lint_prompt.lint_prompt(
        script_text=script,
        prompt=prompt,
        visual_anchor="同一主播、同一背景",
        image_count=kw.pop("images", 0),
        video_count=kw.pop("videos", 0),
        **kw,
    )


GOOD = (
    "全片一致的画面基底：同一主播、同一背景\n"
    "画面中不出现任何文字、字幕、标题、水印；字幕只能后期合成。\n"
    "固定镜头。构图：竖屏 9:16 半身中景。\n"
    "自然肢体动作：抬手示意。\n"
    "语气：自然清晰。\n"
    "人物面对镜头开口说话。\n"
    "口播台词：今天教你三招"
)


def test_a_complete_spoken_prompt_passes():
    assert _lint(GOOD)["ok"] is True


def test_h3_native_labels_are_accepted_without_adding_the_generic_label():
    scene = GOOD.replace("口播台词：今天教你三招", "(S1) <d>[Chinese] 今天</d> (S2) <d>[Chinese] 教你三招</d>")
    assert _lint(scene)["ok"]
    assert not _lint(scene + "\n口播台词：今天教你三招")["ok"]
    assert not _lint(scene, speech=False)["ok"]
    assert not _lint(scene, script="换一句")["ok"]


def test_a_missing_verbatim_line_is_caught():
    report = _lint(GOOD.replace("口播台词：今天教你三招", "说点什么"))

    assert report["ok"] is False
    assert any(issue["code"] == "dialogue_exact" for issue in report["issues"])


def test_an_at_sign_is_caught_because_the_model_reads_it_aloud():
    """Production STT heard "艾博南宁的姐妹…" for a prompt ending "@南宁的姐妹…"."""
    report = _lint(GOOD.replace("口播台词：", "面对镜头说出@"))

    assert report["ok"] is False
    assert {"dialogue_at_sign", "dialogue_exact"} <= {issue["code"] for issue in report["issues"]}


def test_the_label_is_found_in_a_one_paragraph_prompt():
    """Agents often write the whole prompt on one line, the label last."""
    paragraph = (
        "全片一致的画面基底：同一主播、同一背景。画面中不出现任何文字、字幕、标题、水印。"
        "固定镜头，半身中景。自然肢体动作：抬手示意。语气：自然清晰。口播台词：今天教你三招"
    )
    report = _lint(paragraph)

    assert report["ok"] is True
    assert report["warnings"] == []


def test_broll_drops_the_performance_rules_but_keeps_continuity():
    """A shot with nobody in it has no line, framing or tone to check."""
    bare = "全片一致的画面基底：同一主播、同一背景\n城市清晨的空镜。\n无字幕。"

    assert _lint(bare, script="城市空镜", speech=False)["ok"] is True
    assert _lint(bare)["ok"] is False


def test_a_bare_no_subtitles_still_passes_but_is_called_weak_and_late():
    """2026-10-15 (Gaode, crab-voucher): every prompt said 无字幕 twice and Seedance
    2.0 still drew the line into shots 4–5. The weak form is not a failure —
    thousands of recipes use it — but the linter says what to write instead,
    and that it belongs with the picture, before the spoken line."""
    weak = GOOD.replace("画面中不出现任何文字、字幕、标题、水印；字幕只能后期合成。\n", "")
    weak += "\n无字幕，字幕只能后期合成。"
    report = _lint(weak)

    assert report["ok"] is True
    codes = {w.split("]")[0].strip("[") for w in report["warnings"]}
    assert codes == {"no_subtitles_weak", "no_subtitles_late"}
    assert any("画面中不出现任何文字、字幕、标题、水印" in w for w in report["warnings"])

    # strong wording after the line: only the placement is questioned
    late = GOOD.replace("画面中不出现任何文字、字幕、标题、水印；字幕只能后期合成。\n", "")
    late += "\n画面中不出现任何文字、字幕、标题、水印；字幕只能后期合成。"
    assert [w.split("]")[0] for w in _lint(late)["warnings"]] == ["[no_subtitles_late"]

    # nothing at all is still the failure it always was
    none = GOOD.replace("画面中不出现任何文字、字幕、标题、水印；字幕只能后期合成。\n", "")
    assert any(issue["code"] == "no_subtitles" for issue in _lint(none)["issues"])
    # the rule book carries the strong form as its example
    assert lint_prompt.PROMPT_LINT_RULES["no_subtitles"]["accepted_examples"][0].startswith("画面中不出现任何文字")


def test_a_reference_number_with_no_such_asset_is_caught():
    report = _lint(GOOD + "\n参考图片2 是产品图。", images=1)

    assert any(issue["code"] == "invalid_image_reference" for issue in report["issues"])


def test_urls_and_asset_ids_are_kept_out_of_prompt_text():
    report = _lint(GOOD + "\n参考 https://oss.example/a.png")

    assert any(issue["code"] == "unsafe_asset_reference" for issue in report["issues"])


def test_the_line_length_rule_is_advisory_because_the_model_is_authority():
    warned = _lint(GOOD.replace("今天教你三招", "今" * 44), script="今" * 44)
    longer = _lint(GOOD.replace("今天教你三招", "今" * 60), script="今" * 60)

    assert warned["ok"] is True and warned["warnings"]
    assert longer["ok"] is True and longer["warnings"]


# ── the loose notebook ──────────────────────────────────────────────────────

def test_state_records_shots_without_ordering_them(tmp_path):
    env = {"VIDEO_STATE_ROOT": str(tmp_path), "PATH": "/usr/bin:/bin"}
    run = lambda *a: subprocess.run(
        [sys.executable, str(SCRIPTS / "state.py"), *a], check=True, env=env,
        capture_output=True, text=True,
    )
    run("init", "--slug", "s", "--title", "t")
    run("shot", "--slug", "s", "--index", "3", "--job", "video_c")
    run("shot", "--slug", "s", "--index", "1", "--job", "video_a")
    shown = run("show", "--slug", "s").stdout

    data = json.loads(shown)
    assert [item["index"] for item in data["shots"]] == [1, 3]
    assert data["title"] == "t"


def _skill_docs():
    """SKILL.md plus the workflow files that hold its step detail since the
    2026-11-28 split (688d621b): steps 0–3 and 4–8."""
    return "\n".join(
        (SCRIPTS.parent / name).read_text(encoding="utf-8")
        for name in ("SKILL.md", "references/workflow-plan.md", "references/workflow-produce.md")
    )


def test_skill_points_at_the_sandbox_path_not_a_relative_one():
    """The scripts run where bash runs, which is not where SKILL.md is served.

    SKILL.md is read from the backend host and wins over any sandbox copy, so
    a relative `scripts/...` path would resolve against the wrong machine and
    every invocation would fail with "no such file".
    """
    text = (SCRIPTS.parent / "SKILL.md").read_text(encoding="utf-8")
    docs = _skill_docs()
    quality = (SCRIPTS.parent / "references/quality.md").read_text(encoding="utf-8")

    assert "S=/opt/openbox/skills/video-production/scripts" in text
    for name in ("state.py", "split_script.py", "plan_shots.py"):
        assert f"$S/{name}" in text, name
    assert "$S/lint_prompt.py" in docs
    # Card 3's local-file checks. build_ass.py + compose.sh are no longer
    # taught: 7c8fa116 retired the sandbox ffmpeg cut, every edit is IMS.
    for name in ("extract_audio.sh", "compare_transcript.py", "extract_frames.sh"):
        assert f"$S/{name}" in quality, name

    # The references are read in the sandbox too, so a relative path there
    # fails exactly the same way.
    for doc in (SCRIPTS.parent / "references").iterdir():
        body = doc.read_text(encoding="utf-8")
        assert "`scripts/" not in body, doc.name
        assert "\nscripts/" not in body, doc.name


def test_the_skill_shows_the_flags_each_script_actually_takes():
    """A usage-error round trip is avoidable: argparse needs the flag names."""
    docs = _skill_docs()
    quality = (SCRIPTS.parent / "references/quality.md").read_text(encoding="utf-8")

    for shown_in, script, flags in (
        (docs, "lint_prompt.py", ("--prompt-file", "--anchor")),
        (quality, "compare_transcript.py", ("--intended", "--heard")),
    ):
        source = (SCRIPTS / script).read_text(encoding="utf-8")
        for flag in flags:
            assert flag in shown_in, (script, flag)
            assert f'add_argument("{flag}"' in source, (script, flag)


def test_the_skill_says_to_fan_out_shots_rather_than_walk_them():
    """One-at-a-time submission multiplies the wait by the number of shots.

    A run on 2026-09-01 submitted four paid generations six minutes apart, and
    one of them was a whole-script single take the agent then discarded after
    splitting — a duplicate of shot 1, paid for twice over.
    """
    flowed = " ".join((SCRIPTS.parent / "SKILL.md").read_text(encoding="utf-8").split())
    produce = " ".join(
        (SCRIPTS.parent / "references/workflow-produce.md").read_text(encoding="utf-8").split()
    )

    # 7c8fa116: each shot goes out once it is ready, alongside the others
    # that are, and the agent then waits on all of them at once.
    assert "other ready shots in the same response" in flowed
    assert "In the same response, dispatch other ready shots" in produce
    assert "once for this run’s batch" in flowed
    assert "Split first, then generate" in flowed
    # Concurrent shots finish out of order, so each needs its own number.
    assert "`shot=<N>`" in flowed


def test_the_skill_says_one_current_take_per_shot():
    """A retry left both takes of the same line in the delivered segment list.

    Two takes of one sentence reads as a broken video, not as a retry, so the
    rule is explicit: :v2 supersedes :v1 and only current takes are composed.
    """
    text = (SCRIPTS.parent / "SKILL.md").read_text(encoding="utf-8")
    quality = (SCRIPTS.parent / "references/quality.md").read_text(encoding="utf-8")

    assert "One shot has exactly one current take" in text
    assert "supersedes" in text and "supersedes" in quality


def _plan(*lines, target=0, max_seconds=30):
    argv = [sys.executable, str(SCRIPTS / "plan_shots.py"),
            "--json", "--max-shot-seconds", str(max_seconds)]
    for line in lines:
        argv += ["--line", line]
    if target:
        argv += ["--target", str(target)]
    done = subprocess.run(argv, capture_output=True, text=True, check=True)
    return json.loads(done.stdout)


def test_duration_follows_the_line_not_a_divided_total():
    """The model fills whatever time it is given.

    Measured 2026-09-01: a 13-character line asked to fill 5s came back with
    audible padding (2.6 chars/s), while 32 characters in 6s raced at 5.3.
    Both are the same mistake — a duration picked before the text was written.
    """
    plan = _plan("早上赶时间，也别随便对付早餐。",
                 "第三个办法，优先保证蛋白质：鸡蛋、牛奶、豆浆任选一样，再配主食和水果，更顶饱。")

    short, long = plan["shots"]
    assert short["seconds"] < long["seconds"]
    for shot in plan["shots"]:
        assert 3.0 <= shot["rate"] <= 5.0, shot


def test_a_short_line_never_gets_a_shot_that_is_mostly_silence():
    plan = _plan("好的。")

    assert plan["shots"][0]["seconds"] >= 3


def test_the_total_is_reported_not_forced_to_the_target():
    """Squeezing the script to hit the asked-for total is what caused padding."""
    plan = _plan(
        "早上赶时间，也别随便对付早餐。",
        "第一个办法，提前准备：晚上把鸡蛋煮好，搭配全麦面包和水果，拿了就走。",
        "第二个办法，选择免开火组合：无糖酸奶加燕麦，再放一把坚果，三分钟就能吃。",
        "第三个办法，优先保证蛋白质：鸡蛋、牛奶、豆浆任选一样，再配主食和水果，更顶饱。",
        "记住，早餐不用复杂，营养搭配好，快速也能吃得健康！",
        target=30,
    )

    assert plan["total_seconds"] > 30
    assert plan["drift_seconds"] > 0
    assert "Cut about" in plan["advice"]


def test_a_line_past_the_model_ceiling_says_to_split_it():
    plan = _plan("这是一句非常长的台词。" * 12, max_seconds=10)

    shot = plan["shots"][0]
    assert shot["seconds"] == 10
    assert "split this line" in shot["note"]


def test_latin_words_are_read_as_words_not_letters():
    """"SuperResolution" is one spoken word, not fifteen characters of speech."""
    plan = _plan("试试 SuperResolution 这个功能。")

    assert plan["shots"][0]["spoken_chars"] < 15


def test_the_skill_plans_shot_length_from_the_text():
    """Prose wraps, so match the sentence with its line breaks collapsed."""
    text = (SCRIPTS.parent / "SKILL.md").read_text(encoding="utf-8")
    flowed = " ".join(text.split())

    assert "plan_shots.py" in flowed
    assert "Never divide the requested total by the shot count" in flowed


def test_pace_is_the_callers_choice_not_a_baked_in_constant():
    """A meditation script and a promo do not read at the same speed.

    The agent knows which one it just wrote; the script cannot infer it, so
    --rate is how that judgement reaches the arithmetic.
    """
    line = "下班回家，先别刷手机，试试这两个放松的方法，效果很好。"

    calm = _plan(line)["shots"][0]["seconds"]
    energetic = _plan(line)["shots"][0]["seconds"]
    assert calm == energetic  # same default

    import json as _json
    def at(rate):
        argv = [sys.executable, str(SCRIPTS / "plan_shots.py"), "--json",
                "--rate", str(rate), "--line", line]
        return _json.loads(subprocess.run(argv, capture_output=True, text=True,
                                          check=True).stdout)["total_seconds"]

    assert at(3.4) > at(4.6)


def test_the_skill_tells_the_agent_to_pick_a_pace():
    flowed = " ".join((SCRIPTS.parent / "SKILL.md").read_text(encoding="utf-8").split())

    assert "--rate" in flowed
    assert "Choose `--rate` from the piece you just wrote" in flowed


def test_the_planner_respects_a_model_floor():
    """Seedance refuses anything under 4s, so a 3s plan wastes the submit."""
    import json as _json
    argv = [sys.executable, str(SCRIPTS / "plan_shots.py"), "--json",
            "--min-shot-seconds", "4", "--max-shot-seconds", "15",
            "--line", "早上好。"]
    plan = _json.loads(subprocess.run(argv, capture_output=True, text=True,
                                      check=True).stdout)

    assert plan["shots"][0]["seconds"] >= 4


def test_the_skill_takes_both_bounds_from_the_model():
    flowed = " ".join((SCRIPTS.parent / "SKILL.md").read_text(encoding="utf-8").split())

    assert "--min-shot-seconds" in flowed
    assert "--max-shot-seconds" in flowed
    assert "Seedance takes 4–15s, Wan 3.0 takes 2–30s" in flowed


def test_the_model_guide_records_where_smart_duration_actually_works():
    """"Accepted" and "honoured" differ, and the guide has to say which.

    Seedance 2.0 returned 12.05s for -1 — a length it chose. The three SD
    tiers accept -1 and return 5.06s, which is the default, so there is no
    evidence the model chose anything.
    """
    guide = (SCRIPTS.parent / "references/model-guide.md").read_text(encoding="utf-8")
    flowed = " ".join(guide.split())

    assert "12.05s" in flowed and "5.06s" in flowed
    assert "2–30 on this deployment" in flowed


def test_the_skill_tells_the_agent_to_send_an_explicit_duration():
    """-1 is fine for one clip and wrong for a cut.

    A length the model picks per shot makes the total drift from the script
    and pulls the captions out of step with the pauses, one shot at a time.
    """
    flowed = " ".join((SCRIPTS.parent / "SKILL.md").read_text(encoding="utf-8").split())
    guide = " ".join(
        (SCRIPTS.parent / "references/model-guide.md").read_text(encoding="utf-8").split()
    )

    assert "Always send an explicit duration; do not use `-1`" in flowed
    assert "Use an explicit duration for anything that gets cut together" in guide


def test_the_guide_shows_probed_edges_not_just_a_range():
    """A range copied from docs and one probed at both edges look the same.

    Only one of them tells you the gateway honours it — MiniMax's 4-15 came
    from constants until 4/7/15 were generated and measured at 4.46/7.30/15.08s.
    """
    guide = " ".join(
        (SCRIPTS.parent / "references/model-guide.md").read_text(encoding="utf-8").split()
    )

    assert "15.08s" in guide and "30.02s" in guide
    assert "never clamped" in guide


def test_the_skill_forbids_probing_and_reads_the_menu_first():
    """Ordering matters: step 3 needs limits step 6 used to fetch.

    An agent that reaches the planning step without the capability table can
    only guess, and each guess it validates by submitting costs money.
    """
    text = (SCRIPTS.parent / "SKILL.md").read_text(encoding="utf-8")
    flowed = " ".join(text.split())

    assert "Never probe for parameters" in flowed
    assert "Read the menu first" in flowed
    # The no-probe rule has to precede the step that needs the numbers.
    assert text.index("Never probe") < text.index("Split at meaning")
    assert "spends real money on each guess" in flowed


# ── looking at the picture, not just listening to it ────────────────────────

def _stub_ffmpeg(tmp_path):
    """ffprobe answers 12.4 s; ffmpeg writes exactly the frames it is asked for."""
    binaries = tmp_path / "bin"
    binaries.mkdir()
    (binaries / "ffprobe").write_text("#!/bin/sh\necho 12.4\n")
    (binaries / "ffmpeg").write_text(
        "#!/bin/sh\n"
        "out=''; n=0\n"
        "while [ $# -gt 0 ]; do case \"$1\" in -frames:v) n=\"$2\"; shift 2;; *) out=\"$1\"; shift;; esac; done\n"
        "echo \"$@\" > /dev/null\n"
        "i=1; while [ $i -le $n ]; do printf jpg > \"$(printf \"$out\" $i)\"; i=$((i+1)); done\n"
    )
    for item in binaries.iterdir():
        item.chmod(0o755)
    return {"PATH": f"{binaries}:/usr/bin:/bin"}


def test_extract_frames_spreads_the_frames_over_the_clip_and_says_when_each_was_taken(tmp_path):
    """Card 3's fallback picture check: the agent needs to know which second a
    frame shows to report "字幕出现在 8–11 秒", so the script says so."""
    out = tmp_path / "frames"
    done = subprocess.run(
        ["bash", str(SCRIPTS / "extract_frames.sh"), "shot4.mp4", str(out), "--frames", "6"],
        env=_stub_ffmpeg(tmp_path), capture_output=True, text=True, check=True,
    )

    report = json.loads(done.stdout)
    assert report["duration"] == 12.4 and report["frames_produced"] == 6
    assert [f["sec"] for f in report["frames"]] == [0.0, 2.1, 4.1, 6.2, 8.3, 10.3]
    assert all(Path(f["file"]).is_file() for f in report["frames"])


def test_extract_frames_usage_errors_exit_two_like_the_other_scripts(tmp_path):
    env = _stub_ffmpeg(tmp_path)
    for argv in (["shot4.mp4"], ["shot4.mp4", str(tmp_path / "x"), "--frames", "0"],
                 ["shot4.mp4", str(tmp_path / "x"), "--bogus"]):
        done = subprocess.run(["bash", str(SCRIPTS / "extract_frames.sh"), *argv],
                              env=env, capture_output=True, text=True)
        assert done.returncode == 2, argv


def test_the_skill_looks_at_every_takes_frames_before_card_3():
    """STT passed the crab-voucher takes that carried burnt, misspelt captions.

    2026-10-15, Gaode production: 无字幕 twice per prompt, shots 4–5 captioned
    anyway (限时 drawn as 随时), 97.8%/100% similarity, delivered as 纯净无字幕.
    The card has to show what the frames contain, with a reshoot option, and a
    picture nobody looked at is never reported as clean.
    """
    text = (SCRIPTS.parent / "SKILL.md").read_text(encoding="utf-8")
    flowed = " ".join(text.split())
    frontmatter = text.split("---", 2)[1]
    produce = " ".join(
        (SCRIPTS.parent / "references/workflow-produce.md").read_text(encoding="utf-8").split()
    )
    quality = (SCRIPTS.parent / "references/quality.md").read_text(encoding="utf-8")
    recipes = (SCRIPTS.parent / "references/prompt-recipes.md").read_text(encoding="utf-8")

    assert "  - video_analyze\n" in frontmatter
    assert 'video_analyze(action="screen_text"' in text
    # 7c8fa116: card 3 starts from the backend's background `review`; the
    # screen-text fallback and the verdict rules live in quality.md, where
    # step 7 sends the agent.
    assert "picture text" in flowed and "references/quality.md" in text
    assert '"$S/extract_frames.sh"' in quality
    assert "画面文字未检查" in quality and "永远不能把没看过的画面说成“纯净无字幕”" in quality
    assert "If inspection is unavailable, mark the unverified item for review" in produce
    assert "**画面文字 suspect**：存在意外文字" in quality and "或画面文字未检查" in quality
    assert "重拍该段" in quality and "用户选了“不配字幕”时尤其不能静默交付" in quality
    assert "画面文字检查使用 GPT 额度" in quality and "the sampled times" in produce
    # the stronger prompt wording is advice; the frames are the check
    assert "画面中不出现任何文字、字幕、标题、水印" in produce
    assert "Full negative wording up front lowers the odds" in flowed
    assert '`video_analyze(action="screen_text")` on every take is what catches it' in flowed
    assert "prompt 里的否定只能降概率，看画面才是验收" in quality

    assert "2026-10-15" in quality and "限时" in quality and "随时" in quality
    assert "画面文字检查（每个 take 必做）" in quality
    assert "抽帧检出" in quality and "检到即重拍" in quality
    assert "2026-10-15" in recipes and "这只能降低概率" in recipes
