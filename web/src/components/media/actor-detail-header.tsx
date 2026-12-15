import { Badge, Button, Group, Menu, Text } from "@mantine/core";
import {
  IconCheck,
  IconEraser,
  IconFilter,
  IconLock,
  IconLockOpen,
  IconPencil,
  IconRefresh,
  IconTrash,
} from "@tabler/icons-react";
import { Link } from "@tanstack/react-router";
import { OriginCrumb } from "@/components/common/origin-crumb";
import { useTranslation } from "react-i18next";
import type { ActorField, ActorResponse, CacheKind } from "@/client/types.gen";
import { PageHeader } from "@/components/common/page-header";
import { FavoriteStarButton } from "@/components/media/favorite-star";
import { LockToggle, type LockProps } from "@/components/media/field-lock";
import { ACTOR_FIELD_LABEL_KEY, LOCKABLE_ACTOR_FIELDS } from "@/lib/actors/fields";
import { metaSearchForFacet } from "@/lib/facets";

export interface ActorDetailHeaderProps {
  actor: ActorResponse;
  scrapePending: boolean;
  clearPending: boolean;
  favoritePending: boolean;
  locksPending: boolean;
  allLocked: boolean;
  lockedFields: ReadonlySet<ActorField>;
  lockProps: (field: ActorField) => LockProps<ActorField>;
  onToggleFavorite: () => void;
  onToggleLock: (field: ActorField) => void;
  onApplyLocks: (fields: readonly ActorField[]) => void;
  onScrape: (useCache: CacheKind[]) => void;
  onEdit: () => void;
  onClear: () => void;
  onDelete: () => void;
  /** (fork) 来处地址; 有则面包屑第一节指回来处. */
  from?: string;
}

/** 演员详情页头 (fork): 面包屑 + 名字 / 收藏 + 计数性别徽标, 动作在右侧 (原先放在信息列底部). */
export function ActorDetailHeader({
  actor,
  scrapePending,
  clearPending,
  favoritePending,
  locksPending,
  allLocked,
  lockedFields,
  lockProps,
  onToggleFavorite,
  onToggleLock,
  onApplyLocks,
  onScrape,
  onEdit,
  onClear,
  onDelete,
  from,
}: ActorDetailHeaderProps) {
  const { t } = useTranslation(["metadata", "common"]);
  return (
    <PageHeader
      breadcrumbs={[
        <OriginCrumb
          key="actors"
          from={from}
          fallbackTo="/actors"
          fallbackLabel={t("actors.title")}
        />,
      ]}
      title={
        <Group component="span" gap="xs" align="center" wrap="nowrap">
          <span>{actor.name}</span>
          <FavoriteStarButton
            isFavorite={actor.is_favorite}
            loading={favoritePending}
            iconSize={20}
            onToggle={onToggleFavorite}
          />
        </Group>
      }
      description={
        <Group gap="sm" align="center">
          <Badge size="lg" variant="light">
            {t("browse.count", { count: actor.count })}
          </Badge>
          <Badge size="lg" variant="outline">
            {t(`browse.person.gender_${actor.gender ?? "unknown"}`)}
          </Badge>
          <LockToggle {...lockProps("gender")} />
        </Group>
      }
      actions={
        <>
          <Menu shadow="md" position="bottom-start">
            <Menu.Target>
              <Button
                variant="default"
                leftSection={<IconRefresh size={16} />}
                loading={scrapePending}
              >
                {t("browse.scrapeActor")}
              </Button>
            </Menu.Target>
            <Menu.Dropdown>
              <Menu.Item onClick={() => onScrape(["metadata", "trans"])}>
                <Text size="sm">{t("common:actions.scrapeNormal")}</Text>
                <Text size="xs" c="dimmed">
                  {t("common:actions.scrapeNormalDesc")}
                </Text>
              </Menu.Item>
              <Menu.Item onClick={() => onScrape([])}>
                <Text size="sm">{t("common:actions.scrapeForce")}</Text>
                <Text size="xs" c="dimmed">
                  {t("common:actions.scrapeForceDesc")}
                </Text>
              </Menu.Item>
            </Menu.Dropdown>
          </Menu>
          <Link
            to="/meta"
            search={metaSearchForFacet("actor", actor.id)}
            style={{ textDecoration: "none" }}
          >
            <Button variant="default" leftSection={<IconFilter size={16} />} component="span">
              {t("actors.goToLibrary")}
            </Button>
          </Link>
          <Button variant="default" leftSection={<IconPencil size={16} />} onClick={onEdit}>
            {t("common:actions.edit")}
          </Button>
          <Menu shadow="md" position="bottom-start">
            <Menu.Target>
              <Button
                variant={allLocked ? "light" : "default"}
                color="yellow"
                leftSection={<IconLock size={16} />}
                loading={locksPending}
              >
                {t("actors.lockManage")}
              </Button>
            </Menu.Target>
            <Menu.Dropdown>
              <Menu.Item onClick={() => onApplyLocks(allLocked ? [] : LOCKABLE_ACTOR_FIELDS)}>
                {allLocked ? t("lock.clearAll") : t("lock.all")}
              </Menu.Item>
              <Menu.Divider />
              {LOCKABLE_ACTOR_FIELDS.map((field) => (
                <Menu.Item
                  key={field}
                  onClick={() => onToggleLock(field)}
                  leftSection={
                    lockedFields.has(field) ? <IconLock size={14} /> : <IconLockOpen size={14} />
                  }
                  rightSection={lockedFields.has(field) ? <IconCheck size={14} /> : undefined}
                >
                  {t(ACTOR_FIELD_LABEL_KEY[field])}
                </Menu.Item>
              ))}
            </Menu.Dropdown>
          </Menu>
          <Button
            variant="default"
            leftSection={<IconEraser size={16} />}
            loading={clearPending}
            onClick={onClear}
          >
            {t("actors.clearPerson")}
          </Button>
          <Button
            variant="light"
            color="red"
            leftSection={<IconTrash size={16} />}
            onClick={onDelete}
          >
            {t("common:actions.delete")}
          </Button>
        </>
      }
    />
  );
}
