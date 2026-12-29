// (fork) 系列封面: 最新 4 部拼成 2x2, 撑满外层的比例框 (标记由调用方叠在整张上).
import { Box } from "@mantine/core";
import { ProxyImage } from "@/components/media/proxy-image";
import { proxyImageUrl } from "@/lib/utils";

export const MOSAIC_SIZE = 4;

export function CoverMosaic({ urls, label }: { urls: readonly string[]; label?: string }) {
  return (
    <Box
      data-testid="cover-mosaic"
      role="img"
      aria-label={label}
      style={{
        display: "grid",
        gridTemplateColumns: "repeat(2, minmax(0, 1fr))",
        gridTemplateRows: "repeat(2, minmax(0, 1fr))",
        width: "100%",
        height: "100%",
        overflow: "hidden",
      }}
    >
      {urls.slice(0, MOSAIC_SIZE).map((url, index) => (
        <Box key={`${url}-${index}`} style={{ overflow: "hidden", minWidth: 0, minHeight: 0 }}>
          <ProxyImage
            src={proxyImageUrl(url) ?? url}
            alt=""
            loading="lazy"
            referrerPolicy="no-referrer"
            style={{ display: "block", width: "100%", height: "100%", objectFit: "cover" }}
          />
        </Box>
      ))}
    </Box>
  );
}
