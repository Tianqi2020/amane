// (fork) 审核表里的番号 (链到影片页) 加标题两行.
import { Text } from "@mantine/core";
import { OriginLink } from "@/components/common/origin-link";

export function ReviewFilmCell({
  metadataId,
  number,
  title,
}: {
  metadataId: number;
  number: string | null | undefined;
  title: string | null | undefined;
}) {
  return (
    <>
      <OriginLink
        kind="meta"
        id={metadataId}
        style={{
          color: "var(--mantine-color-anchor)",
          fontWeight: 600,
          fontSize: "var(--mantine-font-size-sm)",
        }}
      >
        {number}
      </OriginLink>
      {title != null && (
        <Text size="xs" c="dimmed" lineClamp={2}>
          {title}
        </Text>
      )}
    </>
  );
}
