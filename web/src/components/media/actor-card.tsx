import { AspectRatio, Box, Card, Center, Group, Stack, Text } from "@mantine/core";
import {
  IconCalendar,
  IconGenderFemale,
  IconGenderMale,
  IconLanguageOff,
  IconMovie,
} from "@tabler/icons-react";
import { Link } from "@tanstack/react-router";
import { memo, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ActorResponse } from "@/client/types.gen";
import { OverlayChip, OverlayChipLabel } from "@/components/media/overlay-chip";
import { ProxyImage } from "@/components/media/proxy-image";
import { ageFromBirthday, birthdayLabel as formatBirthday } from "@/lib/format-birthday";
import { proxyImageUrl } from "@/lib/utils";
import { useShownNames } from "@/lib/localized-names"; // (fork)
import { useInheritedFrom } from "@/lib/origin";

interface ActorCardProps {
  item: ActorResponse;
}

/** 海报墙性别符号角标: 仅已知性别渲染, unknown 不显示 (避免满墙灰色符号噪音). */
const GENDER_CHIP = {
  female: {
    Icon: IconGenderFemale,
    color: "var(--mantine-color-pink-3)",
    label: "browse.person.genderFemale",
  },
  male: {
    Icon: IconGenderMale,
    color: "var(--mantine-color-blue-3)",
    label: "browse.person.genderMale",
  },
} as const;

export const ActorCard = memo(function ActorCard({ item }: ActorCardProps) {
  const { t } = useTranslation("metadata");
  // (fork) 详情页内嵌的卡片: 把详情页收到的来处原样带下去.
  const inheritedFrom = useInheritedFrom();
  const name = useShownNames()("actor", item.name).text; // (fork) 名称中文版
  const [errored, setErrored] = useState(false);
  const imageUrl = proxyImageUrl(item.image_urls?.[0]);
  const showImage = Boolean(imageUrl) && !errored;
  const age = ageFromBirthday(item.birthday);
  const birthdayLabel = formatBirthday(item.birthday, t);
  const heightLabel = item.height != null ? t("browse.person.cm", { value: item.height }) : null;
  const metaBits = [heightLabel, item.cup ? t("actors.cupShort", { cup: item.cup }) : null].filter(
    (v): v is string => Boolean(v),
  );
  const genderChip =
    item.gender === "female" || item.gender === "male" ? GENDER_CHIP[item.gender] : null;

  return (
    <Link
      to="/actors/$actorId"
      params={{ actorId: String(item.id) }}
      search={inheritedFrom}
      style={{ textDecoration: "none", color: "inherit", display: "block" }}
    >
      <Card padding={0} radius="md" withBorder style={{ overflow: "hidden" }}>
        <Box pos="relative">
          <AspectRatio ratio={0.75}>
            {showImage ? (
              <ProxyImage
                src={imageUrl}
                alt={item.name}
                referrerPolicy="no-referrer"
                style={{ display: "block", width: "100%", height: "100%", objectFit: "cover" }}
                onError={() => setErrored(true)}
              />
            ) : (
              <Center bg="var(--mantine-color-default-hover)" h="100%">
                <Text size="sm" c="dimmed" ta="center" px="xs" lineClamp={2}>
                  {name}
                </Text>
              </Center>
            )}
          </AspectRatio>
          <Box pos="absolute" top={6} right={6}>
            <OverlayChip>
              <IconMovie size={11} color="var(--mantine-color-grape-3)" />
              <OverlayChipLabel>{item.count}</OverlayChipLabel>
            </OverlayChip>
          </Box>
          {genderChip != null && (
            <Box pos="absolute" top={6} left={6}>
              <OverlayChip title={t(genderChip.label)} aria-label={t(genderChip.label)}>
                <genderChip.Icon size={12} color={genderChip.color} />
              </OverlayChip>
            </Box>
          )}
          {item.overview_translation_status === "failed" && (
            <Box pos="absolute" bottom={6} left={6}>
              <OverlayChip title={t("browse.overviewTranslation.failedTitle")}>
                <IconLanguageOff size={12} color="var(--mantine-color-red-4)" />
                <OverlayChipLabel>{t("browse.overviewTranslation.failedShort")}</OverlayChipLabel>
              </OverlayChip>
            </Box>
          )}
          {age != null && (
            <Box pos="absolute" bottom={6} right={6}>
              <OverlayChip>
                <IconCalendar size={12} color="var(--mantine-color-cyan-3)" />
                <OverlayChipLabel ff="monospace" lts={0.3}>
                  {t("actors.ageShort", { age })}
                </OverlayChipLabel>
              </OverlayChip>
            </Box>
          )}
        </Box>
        <Stack gap={4} p="xs">
          <Text size="sm" fw={600} lineClamp={1} title={name}>
            {name}
          </Text>
          {birthdayLabel && (
            <Group gap={5} wrap="nowrap" align="center" title={birthdayLabel}>
              <Box
                style={{
                  display: "flex",
                  alignItems: "center",
                  justifyContent: "center",
                  flexShrink: 0,
                  width: 18,
                  height: 18,
                  borderRadius: "var(--mantine-radius-sm)",
                  background: "var(--mantine-color-cyan-filled)",
                  color: "var(--mantine-color-white)",
                }}
              >
                <IconCalendar size={11} stroke={2.2} />
              </Box>
              <Text size="xs" fw={600} lineClamp={1} style={{ minWidth: 0, flex: 1 }} c="dimmed">
                {birthdayLabel}
              </Text>
            </Group>
          )}
          {metaBits.length > 0 && (
            <Text size="xs" c="dimmed" lineClamp={1}>
              {metaBits.join(" · ")}
            </Text>
          )}
        </Stack>
      </Card>
    </Link>
  );
});
