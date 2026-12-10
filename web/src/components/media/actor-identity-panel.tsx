import { Badge, Group, Stack, Text } from "@mantine/core";
import { useQuery } from "@tanstack/react-query";
import { useTranslation } from "react-i18next";
import { getActorIdentityOptions } from "@/client/@tanstack/react-query.gen";

/** 演员各站点结果的身份核对判定与待审字段 (只读; 审核操作后续再做). 没有需要关注的记录时不显示. */
export function ActorIdentityPanel({ actorId }: { actorId: number }) {
  const { t } = useTranslation("metadata");
  const { data } = useQuery(getActorIdentityOptions({ path: { actor_id: actorId } }));
  if (!data) return null;
  const flagged = data.records.filter((record) => record.status !== "accepted");
  const pending = data.reviews.filter((review) => review.status === "pending");
  if (flagged.length === 0 && pending.length === 0) return null;

  return (
    <Stack gap="xs">
      <Text fw={600} size="sm">
        {t("actors.identity.title")}
      </Text>
      {pending.map((review) => (
        <Group key={review.field} gap="xs" wrap="wrap">
          <Badge color="yellow" variant="light">
            {review.kind === "suspect"
              ? t("actors.identity.suspect")
              : review.kind === "unverified"
                ? t("actors.identity.unverified")
                : t("actors.identity.conflict")}
          </Badge>
          <Text size="sm">
            {review.field}:{" "}
            {Object.entries(review.candidates)
              .map(([value, sites]) => `${value} (${sites.join(", ")})`)
              .join(" / ")}
          </Text>
        </Group>
      ))}
      {flagged.map((record) => (
        <Group key={record.site} gap="xs" wrap="wrap">
          <Badge color="red" variant="light">
            {record.site}
          </Badge>
          <Text size="sm" c="dimmed">
            {t(`actors.identity.status.${record.status}`, { defaultValue: record.status })}
            {record.reason ? ` · ${record.reason}` : ""}
          </Text>
        </Group>
      ))}
    </Stack>
  );
}
