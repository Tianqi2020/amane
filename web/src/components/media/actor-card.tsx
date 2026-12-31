import { AspectRatio, Box, Card, Center, Group, Stack, Text, Tooltip } from "@mantine/core";
import { IconCalendar } from "@tabler/icons-react";
import { Link } from "@tanstack/react-router";
import { memo, useState } from "react";
import { useTranslation } from "react-i18next";
import type { ActorResponse } from "@/client/types.gen";
import { CoverMarks } from "@/components/cover-marks/cover-marks"; // (fork)
import { ProxyImage } from "@/components/media/proxy-image";
import { ageFromBirthday, birthdayLabel as formatBirthday } from "@/lib/format-birthday";
import { proxyImageUrl } from "@/lib/utils";
import { useShownNames } from "@/lib/localized-names"; // (fork)
import { useInheritedFrom } from "@/lib/origin";

interface ActorCardProps {
  item: ActorResponse;
}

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
          {/* (fork) 封面上的标记, 按「设置 › 封面标记」显示; 性别未知不标, 免得满墙灰色符号 */}
          <CoverMarks
            surface="actor"
            marks={{
              female: item.gender === "female" && { label: t("browse.person.genderFemale") },
              male: item.gender === "male" && { label: t("browse.person.genderMale") },
              films: { label: item.count },
              overview_failed: item.overview_translation_status === "failed" && {
                label: t("browse.overviewTranslation.failedShort"),
                title: t("browse.overviewTranslation.failedTitle"),
              },
              age: age != null && { label: t("actors.ageShort", { age }) },
            }}
          />
        </Box>
        <Stack gap={4} p="xs">
          {/* (fork) */}
          <Tooltip label={name}>
            <Text size="sm" fw={600} lineClamp={1}>
              {name}
            </Text>
          </Tooltip>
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
