// (fork) 视频参数的写法: 编码、宽x高、帧率、码率, 各处按这个顺序与写法显示.

const CODECS: Readonly<Record<string, string>> = { h264: "H264", hevc: "H265", av1: "AV1" };

export interface VideoFacts {
  codec?: string | null;
  width?: number | null;
  height?: number | null;
  fps?: number | null;
  bitrate?: number | null;
}

/** 不知道的部分略去; 时长之类别的内容由调用方拼在前面. */
export function videoFactParts({ codec, width, height, fps, bitrate }: VideoFacts): string[] {
  return [
    codec ? (CODECS[codec] ?? codec.toUpperCase()) : "",
    width != null && height != null && width > 0 ? `${width}x${height}` : "",
    fps != null && fps > 0 ? `${Number(fps.toFixed(2))} fps` : "",
    bitrate != null && bitrate > 0 ? `${(bitrate / 1_000_000).toFixed(1)} Mbps` : "",
  ].filter((part) => part !== "");
}
