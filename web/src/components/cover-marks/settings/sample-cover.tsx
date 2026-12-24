// (fork) 设置页里的示例封面: 图用片库里现有的, 没有或加载失败时用底色; 标记由调用方放.
import { AspectRatio, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { type ReactNode, useState } from "react";
import { useTranslation } from "react-i18next";
import { listActorsOptions, listMetadataOptions } from "@/client/@tanstack/react-query.gen";
import { ProxyImage } from "@/components/media/proxy-image";
import { type CoverSurface, SURFACE_RATIO } from "@/lib/cover-marks/registry";
import { proxyImageUrl } from "@/lib/utils";
import classes from "./cover-mark-settings.module.css";

const SAMPLES = 4;

/** 这种封面的示例图地址, 最多四张. */
export function useSampleImages(surface: CoverSurface): (string | undefined)[] {
  const films = useQuery({
    ...listMetadataOptions({ query: { limit: SAMPLES } }),
    enabled: surface !== "actor",
  });
  const actors = useQuery({
    ...listActorsOptions({ query: { limit: SAMPLES, has_image: true } }),
    enabled: surface === "actor",
  });
  const urls =
    surface === "actor"
      ? (actors.data?.items ?? []).map((actor) => actor.image_urls?.[0])
      : (films.data?.items ?? []).map((film) =>
          surface === "work"
            ? (film.thumb_url ?? film.thumb_urls?.[0])
            : (film.poster_url ?? film.poster_urls?.[0]),
        );
  return urls.map((url) => proxyImageUrl(url));
}

export function SampleCover({
  surface,
  index = 0,
  image,
  children,
}: {
  surface: CoverSurface;
  /** 第几张, 决定底色与示例文字. */
  index?: number;
  image: string | undefined;
  /** 标记与拖动落点. */
  children: ReactNode;
}) {
  const { t } = useTranslation("coverMarks");
  const [failed, setFailed] = useState<string>();
  const n = index + 1;
  const [title, note] = {
    movie: [t("samples.number", { n: 120 + n }), t("samples.title")],
    actor: [t("samples.actor", { n }), t("samples.actorNote")],
    work: [t("samples.number", { n: 120 + n }), t("samples.title")],
    facet: [t("samples.facet"), null],
  }[surface];
  return (
    <div className={classes.cover}>
      <div className={classes.art} data-cover-preview={surface}>
        <AspectRatio ratio={SURFACE_RATIO[surface]}>
          {image && image !== failed ? (
            <ProxyImage
              src={image}
              alt=""
              draggable={false}
              referrerPolicy="no-referrer"
              onError={() => setFailed(image)}
            />
          ) : (
            <div className={classes.blank} data-tint={index % 4} />
          )}
        </AspectRatio>
        {children}
      </div>
      <Stack gap={2} p="xs">
        <Text size="sm" fw={600} lineClamp={1}>
          {title}
        </Text>
        {note && (
          <Text size="xs" c="dimmed" lineClamp={2}>
            {note}
          </Text>
        )}
      </Stack>
    </div>
  );
}
