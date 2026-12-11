"""Verified audio replacement using synthetic media and an in-memory object store."""
import array
import shutil
import subprocess

import pytest

from light import motion_soundtrack

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="requires FFmpeg")


def ffmpeg(*args):
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *map(str, args)], check=True, capture_output=True).stdout


def clip(path, *, color, seconds, audio=None, audio_seconds=None):
    sound = ("-f", "lavfi", "-i", f"aevalsrc={audio}:s=48000:d={audio_seconds or seconds}") if audio else ()
    ffmpeg("-f", "lavfi", "-i", f"color={color}:s=64x48:r=10:d={seconds}", *sound, "-c:v", "libx264",
           "-threads", "1", "-pix_fmt", "yuv420p", "-c:a", "aac", path)


class Objects:
    def __init__(self, files):
        self.files = files
        self.read = []
        self.put = []

    async def get_object_chunks(self, key, *, internal):
        assert internal
        self.read.append(key)
        if key not in self.files:
            raise FileNotFoundError(key)
        yield self.files[key].read_bytes()

    async def put_object_file(self, key, path, *, content_type):
        assert content_type == "video/mp4"
        self.put.append(key)
        shutil.copyfile(path, self.files["picture"].parent / "output.mp4")
        self.files[key] = self.files["picture"].parent / "output.mp4"


def tone_at(pcm, second):
    # Count positive zero crossings in a 0.1 s window to estimate frequency.
    start = int(second * 48000)
    window = pcm[start:start + 4800]
    return 10 * sum(before < 0 <= after for before, after in zip(window, window[1:]))


@pytest.mark.parametrize("length,start,original,io", [(30, 2.5, 35, "assembly"), (5, 1, 4, "stream")])
async def test_whole_video_soundtrack_is_private_continuous_and_keeps_every_frame(tmp_path, length, start, original, io):
    source, video = tmp_path / "source.mp4", tmp_path / "picture.mp4"
    clip(source, color="blue", seconds=original, audio="sin(2*PI*(220*t+5*t*t))")
    clip(video, color="red", seconds=length, audio="sin(2*PI*1000*t)")
    objects = Objects({"picture": video, "sealed-original": source})
    options = {"original_key": "sealed-original", "start_sec": start, "output_key": "final", "max_bytes": 4 * 1024 ** 2}
    if io == "assembly":
        output = tmp_path / "output.mp4"
        await motion_soundtrack.apply_file(objects, video, motion_soundtrack.Soundtrack("sealed-original", start), output)
        assert not objects.put
        assert objects.read == ["sealed-original"]
        assert output.stat().st_size > 0
    else:
        chunks = objects.get_object_chunks("picture", internal=True)
        size = await motion_soundtrack.apply_stream(objects, chunks, **options)
        assert objects.put == ["final"]
        output = objects.files["final"]
        assert 0 < output.stat().st_size == size
    picture_hash = ("-map", "0:v:0", "-c", "copy", "-f", "hash", "-")
    assert ffmpeg("-i", video, *picture_hash) == ffmpeg("-i", output, *picture_hash)

    pcm = array.array("h", ffmpeg("-i", output, "-map", "0:a:0", "-f", "s16le", "-ar", "48000", "-ac", "1", "-"))
    assert len(pcm) / 48000 == pytest.approx(length, abs=0.03)
    assert tone_at(pcm, 0.9) == pytest.approx(220 + 10 * (start + 0.9), abs=12)
    if io == "assembly":
        assert tone_at(pcm, 14.8) == pytest.approx(220 + 10 * (start + 14.8), abs=12)
        assert tone_at(pcm, 15.1) == pytest.approx(220 + 10 * (start + 15.1), abs=12)
    else:
        assert max(abs(sample) for sample in pcm[4 * 48000:]) < 10


@pytest.mark.parametrize("kind", ["silent", "audio_ended", "no_audio", "outside_picture"])
async def test_source_window_must_have_audible_samples_and_fit_the_picture(tmp_path, kind):
    source = tmp_path / "source.mp4"
    tone = "sin(2*PI*440*t)"
    clip(source, color="blue", seconds=8,
         audio={"silent": "0", "audio_ended": tone, "no_audio": None, "outside_picture": tone}[kind],
         audio_seconds=1.5 if kind == "audio_ended" else None)
    track = motion_soundtrack.Soundtrack("source", 3)
    expected = motion_soundtrack.WINDOW_ERROR if kind == "outside_picture" else motion_soundtrack.SOURCE_ERROR
    seconds = 6 if kind == "outside_picture" else 3
    objects = Objects({"source": source})
    with pytest.raises(motion_soundtrack.UnavailableSoundtrack, match=expected):
        await motion_soundtrack.validate_source(objects, track, seconds)
    with pytest.raises(motion_soundtrack.UnavailableSoundtrack, match=expected):
        motion_soundtrack.validate_local_source(source, track.start_sec, seconds)


@pytest.mark.parametrize("kind", ["missing_object", "audio_ended"])
async def test_unavailable_soundtrack_publishes_generated_picture_with_native_audio(tmp_path, kind):
    picture, source = tmp_path / "picture.mp4", tmp_path / "source.mp4"
    clip(picture, color="red", seconds=3, audio="sin(2*PI*1000*t)")
    files = {"picture": picture}
    if kind == "audio_ended":
        clip(source, color="blue", seconds=8, audio="sin(2*PI*440*t)", audio_seconds=1.5)
        files["source"] = source
    objects = Objects(files)
    callback = []

    async def record_fallback():
        assert not objects.put
        callback.append(True)

    size = await motion_soundtrack.apply_stream(
        objects, objects.get_object_chunks("picture", internal=True), original_key="source",
        start_sec=3, output_key="final", max_bytes=4 * 1024 ** 2, on_fallback=record_fallback,
    )
    assert callback == [True] and objects.put == ["final"]
    assert objects.files["final"].read_bytes() == picture.read_bytes()
    assert size == picture.stat().st_size


async def test_output_without_audio_is_rejected_after_successful_mux(tmp_path, monkeypatch):
    picture, source, output = (tmp_path / name for name in ("picture.mp4", "source.mp4", "mixed.mp4"))
    clip(picture, color="red", seconds=3, audio="sin(2*PI*1000*t)")
    clip(source, color="blue", seconds=3, audio="sin(2*PI*440*t)")
    real_run = motion_soundtrack._run

    async def lose_muxed_audio(*argv, timeout):
        if argv[0] == "ffprobe" and argv[-1] == str(output):
            return b'{"streams":[{"codec_type":"video","duration":"3"}]}'
        return await real_run(*argv, timeout=timeout)

    monkeypatch.setattr(motion_soundtrack, "_run", lose_muxed_audio)
    store = Objects({"source": source})
    with pytest.raises(motion_soundtrack.UnavailableSoundtrack):
        await motion_soundtrack.apply_file(store, picture, motion_soundtrack.Soundtrack("source", 0), output)
    assert output.is_file() and not store.put


async def test_picture_clock_falls_back_to_packet_timing_instead_of_audio_duration(monkeypatch):
    async def packets(*argv, timeout):
        assert "v:0" in argv
        return b'{"packets":[{"pts_time":"0.00","duration_time":"0.25"},{"pts_time":"2.75","duration_time":"0.25"}]}'

    from pathlib import Path

    monkeypatch.setattr(motion_soundtrack, "_run", packets)
    length = await motion_soundtrack._picture_duration(
        Path("fragmented.mp4"), [{"codec_type": "video"}, {"codec_type": "audio", "duration": "5"}],
    )
    assert length == 3
