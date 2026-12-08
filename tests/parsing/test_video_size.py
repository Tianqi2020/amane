"""实测画面大小的分档、立体排布推导与帧率标称值: 纯函数表测试."""

import math

import pytest

from amane.parsing import (
    DEFINITION_VALUES,
    StereoFormat,
    VideoSize,
    canonical_definition,
    definition_from_size,
    definition_from_vr_size,
    effective_definition,
    effective_stereo_format,
    frame_rate_label,
    guess_stereo_format,
    max_definition,
    nominal_frame_rate,
    parse_file_info,
)


@pytest.mark.parametrize(
    ("width", "height", "expected"),
    [
        pytest.param(1244, 600, "480p", id="依据值699 (长边折算)"),
        pytest.param(1245, 600, "720p", id="依据值700 (长边折算)"),
        pytest.param(1280, 699, "720p", id="短边699但长边折算720"),
        pytest.param(1920, 999, "1080p", id="短边999但长边折算1080"),
        pytest.param(1920, 1000, "1080p", id="短边1000"),
        pytest.param(2560, 1440, "1080p", id="1440归1080p"),
        pytest.param(3555, 1600, "1080p", id="依据值1999"),
        pytest.param(3556, 1600, "4K", id="依据值2000"),
        pytest.param(3840, 2000, "4K", id="短边2000"),
        pytest.param(7680, 4320, "4K", id="8K也归4K"),
        pytest.param(3840, 1600, "4K", id="宽银幕4K"),
        pytest.param(1920, 800, "1080p", id="宽银幕1080p"),
        pytest.param(1280, 544, "720p", id="宽银幕720p"),
        pytest.param(1080, 1920, "1080p", id="竖屏1080"),
        pytest.param(2160, 3840, "4K", id="竖屏4K"),
        pytest.param(800, 1920, "1080p", id="竖屏宽银幕1080p"),
        pytest.param(1000, 1000, "1080p", id="正方形1000"),
        pytest.param(640, 480, "480p", id="标清"),
        pytest.param(1, 1, "480p", id="极小画面"),
        pytest.param(0, 1080, None, id="宽为0"),
        pytest.param(1920, 0, None, id="高为0"),
        pytest.param(-1920, 1080, None, id="宽为负"),
        pytest.param(1920, -1, None, id="高为负"),
    ],
)
def test_definition_from_size(width: int, height: int, expected: str | None) -> None:
    assert definition_from_size(width, height) == expected


@pytest.mark.parametrize(
    ("width", "height", "stereo", "expected"),
    [
        pytest.param(3599, 1800, None, "1080p", id="3599低于4K取单眼高度"),
        pytest.param(3600, 1800, None, "4K", id="3600"),
        pytest.param(4799, 2400, None, "4K", id="4799"),
        pytest.param(4800, 2400, None, "5K", id="4800"),
        pytest.param(5499, 2750, None, "5K", id="5499"),
        pytest.param(5500, 2750, None, "6K", id="5500"),
        pytest.param(6999, 3500, None, "6K", id="6999"),
        pytest.param(7000, 3500, None, "8K", id="7000"),
        pytest.param(7680, 3840, StereoFormat.FSBS, "8K", id="左右8K"),
        pytest.param(3000, 3000, StereoFormat.FTAB, "1080p", id="上下折半1500"),
        pytest.param(3000, 3000, StereoFormat.HTAB, "1080p", id="上下半高折半"),
        pytest.param(3000, 3000, StereoFormat.FSBS, "4K", id="左右单眼高度即画面高度"),
        pytest.param(3000, 3000, StereoFormat.MVC, "4K", id="MVC单眼高度即画面高度"),
        pytest.param(3000, 3000, None, "4K", id="格式未知取画面高度"),
        pytest.param(1920, 1200, StereoFormat.FTAB, "480p", id="上下折半600"),
        pytest.param(1920, 1400, StereoFormat.FTAB, "720p", id="上下折半700"),
        pytest.param(1920, 1398, StereoFormat.FTAB, "480p", id="上下折半699"),
        pytest.param(0, 1080, None, None, id="宽为0"),
        pytest.param(3840, -1, StereoFormat.FSBS, None, id="高为负"),
    ],
)
def test_definition_from_vr_size(width: int, height: int, stereo: StereoFormat | None, expected: str | None) -> None:
    assert definition_from_vr_size(width, height, stereo) == expected


@pytest.mark.parametrize(
    ("width", "height", "expected"),
    [
        pytest.param(3840, 2020, StereoFormat.FSBS, id="1.9005"),
        pytest.param(3800, 2000, StereoFormat.FSBS, id="恰好1.9"),
        pytest.param(3780, 2000, None, id="1.89"),
        pytest.param(1100, 1000, StereoFormat.FTAB, id="恰好1.1"),
        pytest.param(1110, 1000, None, id="1.11"),
        pytest.param(1920, 1080, None, id="16比9不猜"),
        pytest.param(2000, 4000, StereoFormat.FTAB, id="竖屏比例小于1.1"),
        pytest.param(0, 100, None, id="宽为0"),
        pytest.param(100, -1, None, id="高为负"),
    ],
)
def test_guess_stereo_format(width: int, height: int, expected: StereoFormat | None) -> None:
    assert guess_stereo_format(width, height) == expected


@pytest.mark.parametrize(
    ("manual", "size", "is_vr", "expected"),
    [
        pytest.param(None, VideoSize(width=3840, height=1920), True, StereoFormat.FSBS, id="VR有宽高则猜测"),
        pytest.param(None, VideoSize(width=3840, height=1920), False, None, id="非VR不猜"),
        pytest.param(None, None, True, None, id="无实测不猜"),
        pytest.param(StereoFormat.HSBS, VideoSize(width=3840, height=1920), True, StereoFormat.HSBS, id="手动覆盖猜测"),
        pytest.param(
            StereoFormat.NONE, VideoSize(width=3840, height=1920), True, StereoFormat.NONE, id="手动NONE不被猜测覆盖"
        ),
        pytest.param(StereoFormat.MVC, None, False, StereoFormat.MVC, id="手动值不依赖VR与实测"),
    ],
)
def test_effective_stereo_format(
    manual: StereoFormat | None, size: VideoSize | None, is_vr: bool, expected: StereoFormat | None
) -> None:
    assert effective_stereo_format(manual, size, is_vr) == expected


@pytest.mark.parametrize(
    ("size", "name", "is_vr", "manual", "expected"),
    [
        pytest.param(VideoSize(width=3840, height=2160), "720p", False, None, "4K", id="实测优先于文件名"),
        pytest.param(None, "720p", False, None, "720p", id="无实测回退文件名"),
        pytest.param(None, None, False, None, None, id="两者都无"),
        pytest.param(VideoSize(width=0, height=0), "1080p", False, None, "1080p", id="无效宽高回退文件名"),
        pytest.param(VideoSize(width=7680, height=3840), None, True, None, "8K", id="VR按整幅宽度"),
        pytest.param(VideoSize(width=7680, height=3840), None, False, None, "4K", id="非VR按短边"),
        pytest.param(VideoSize(width=3000, height=3000), None, True, StereoFormat.FTAB, "1080p", id="手动上下折半"),
        pytest.param(VideoSize(width=3000, height=3000), None, True, StereoFormat.NONE, "4K", id="手动NONE取画面高度"),
        pytest.param(VideoSize(width=3000, height=3000), None, True, None, "1080p", id="自动猜测为上下"),
    ],
)
def test_effective_definition(
    size: VideoSize | None, name: str | None, is_vr: bool, manual: StereoFormat | None, expected: str | None
) -> None:
    assert effective_definition(size, name, is_vr=is_vr, manual_stereo_format=manual) == expected


@pytest.mark.parametrize(
    ("fps", "nominal", "label"),
    [
        pytest.param(23.976, 24, "24fps", id="23.976"),
        pytest.param(24.0, 24, "24fps", id="24"),
        pytest.param(25.0, 25, "25fps", id="25"),
        pytest.param(29.97, 30, "30fps", id="29.97"),
        pytest.param(30.0, 30, "30fps", id="30"),
        pytest.param(47.952, 48, "48fps", id="47.952"),
        pytest.param(50.0, 50, "50fps", id="50"),
        pytest.param(59.94, 60, "60fps", id="59.94"),
        pytest.param(60.0, 60, "60fps", id="60"),
        pytest.param(119.88, 120, "120fps", id="119.88"),
        pytest.param(None, None, None, id="None"),
        pytest.param(0.0, None, None, id="0"),
        pytest.param(-24.0, None, None, id="负数"),
        pytest.param(math.nan, None, None, id="NaN"),
        pytest.param(math.inf, None, None, id="无穷"),
    ],
)
def test_frame_rate(fps: float | None, nominal: int | None, label: str | None) -> None:
    assert nominal_frame_rate(fps) == nominal
    assert frame_rate_label(fps) == label


def test_5k_6k_tiers() -> None:
    assert DEFINITION_VALUES.index("8K") < DEFINITION_VALUES.index("6K") < DEFINITION_VALUES.index("5K")
    assert DEFINITION_VALUES.index("5K") < DEFINITION_VALUES.index("4K")
    assert canonical_definition("6k") == "6K"
    assert canonical_definition("5K") == "5K"
    assert max_definition(["4K", "6K", "5K", None, "bogus"]) == "6K"
    assert parse_file_info("MDVR-001 6K.mp4").definition == "6K"
    assert parse_file_info("MDVR-001 5K60.mp4").definition == "5K"
