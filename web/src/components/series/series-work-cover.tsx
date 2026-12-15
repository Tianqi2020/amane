import {
  AspectRatio,
  Badge,
  Box,
  Image,
  Modal,
  SimpleGrid,
  Stack,
  Text,
  UnstyledButton,
} from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { SeriesWorkItem } from "@/client/types.gen";
import { ProxyImage } from "@/components/media/proxy-image";
import { proxyImageUrl } from "@/lib/utils";

export const SERIES_COVER_RATIO = 3 / 2;

export interface SeriesWorkImages {
  number: string;
  cover_url: string | null;
  /** 片库里已有同号影片时它的封面; 有它就用它, 不用缓存图 (已入库的作品不下图). */
  library_cover_url?: string | null;
  image_status: SeriesWorkItem["image_status"];
  cover_local: string | null;
  still_urls: Array<string>;
}

/**
 * 系列作品封面: 优先用刷新清单时缓存到本地的封面 (``cover_local``); 所有候选都是占位图时显示「未找到图片」;
 * 已入库的作品用片库里那部影片的封面; 还没缓存时才临时外链来源封面 (可能是下架后的占位图, 刷新清单后会换成本地图). 有剧照时点封面看剧照.
 */
export function SeriesWorkCover({ work }: { work: SeriesWorkImages }) {
  const { t } = useTranslation("seriesGaps");
  // 记下加载失败的地址而不是布尔值: 刷新后地址变了 (例如缓存图替换外链) 会重新尝试加载.
  const [erroredSrc, setErroredSrc] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  const libraryCover = proxyImageUrl(work.library_cover_url) ?? null;
  const src =
    libraryCover ?? work.cover_local ?? (work.image_status === "pending" ? work.cover_url : null);
  const errored = erroredSrc === src;
  const stills = work.still_urls;

  const placeholder = (
    <Box bg="var(--mantine-color-default-hover)" style={{ display: "grid" }}>
      <Stack gap={2} style={{ placeSelf: "center" }} align="center">
        <Text size="sm" ff="monospace" c="dimmed" ta="center">
          {work.number}
        </Text>
        {work.image_status === "not_found" && (
          <Text size="xs" c="dimmed" ta="center">
            {t("imageNotFound")}
          </Text>
        )}
        {work.image_status === "failed" && (
          <Text size="xs" c="dimmed" ta="center">
            {t("imageFailed")}
          </Text>
        )}
      </Stack>
    </Box>
  );

  const image =
    src && !errored ? (
      libraryCover ? (
        <ProxyImage
          src={src}
          alt={work.number}
          loading="lazy"
          referrerPolicy="no-referrer"
          style={{ objectFit: "cover" }}
          onError={() => setErroredSrc(src)}
        />
      ) : (
        <img
          src={src}
          alt={work.number}
          loading="lazy"
          referrerPolicy="no-referrer"
          style={{ objectFit: "cover" }}
          onError={() => setErroredSrc(src)}
        />
      )
    ) : (
      placeholder
    );

  if (stills.length === 0) {
    return <AspectRatio ratio={SERIES_COVER_RATIO}>{image}</AspectRatio>;
  }
  return (
    <>
      <UnstyledButton
        onClick={() => setOpen(true)}
        aria-label={t("showStills", { count: stills.length })}
        w="100%"
        style={{ display: "block", cursor: "pointer", position: "relative" }}
      >
        <AspectRatio ratio={SERIES_COVER_RATIO}>{image}</AspectRatio>
        <Badge
          variant="filled"
          color="dark"
          size="sm"
          style={{ position: "absolute", right: 6, bottom: 6, pointerEvents: "none" }}
        >
          {t("stillsBadge", { count: stills.length })}
        </Badge>
      </UnstyledButton>
      <Modal opened={open} onClose={() => setOpen(false)} title={work.number} size="xl">
        <SimpleGrid cols={{ base: 2, sm: 3 }} spacing="xs">
          {stills.map((url) => (
            <a key={url} href={url} target="_blank" rel="noreferrer">
              <Image src={url} alt={work.number} loading="lazy" radius="sm" />
            </a>
          ))}
        </SimpleGrid>
      </Modal>
    </>
  );
}
