"""Verified audio replacement using synthetic media and an in-memory object store."""
import array
import shutil
import subprocess

import pytest

from light import motion_soundtrack

pytestmark = pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="requires FFmpeg")


def ffmpeg(*args):
    return subprocess.run(["ffmpeg", "-nostdin", "-v", "error", *map(str, args)], check=True, capture_output=True).stdout


def clip(path, *, color, seconds, audio):
    ffmpeg("-f", "lavfi", "-i", f"color={color}:s=64x48:r=10:d={seconds}",
           "-f", "lavfi", "-i", f"aevalsrc={audio}:s=48000:d={seconds}", "-c:v", "libx264",
           "-threads", "1", "-pix_fmt", "yuv420p", "-c:a", "aac", path)


class Objects:
    def __init__(self, files):
        self.files = files
        self.read = []
        self.put = []

    async def get_object_chunks(self, key, *, internal):
        assert internal
        self.read.append(key)
        yield self.files[key].read_bytes()

    def presign_get(self, key, *, expires_sec, internal):
        assert internal and expires_sec <= 300
        self.read.append(key)
        return str(self.files[key])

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
