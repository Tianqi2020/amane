import {
  Badge,
  Button,
  Checkbox,
  Group,
  Loader,
  Modal,
  Stack,
  Table,
  Text,
  TextInput,
} from "@mantine/core";
import { useDebouncedValue } from "@mantine/hooks";
import { IconListCheck, IconSearch, IconTrash } from "@tabler/icons-react";
import { keepPreviousData, useQuery } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { useLocalEnumPref } from "@/lib/ui-prefs";
import { useTranslation } from "react-i18next";
import { listFacetRulesOptions } from "@/client/@tanstack/react-query.gen";
import type { FacetKind, FacetRuleResponse } from "@/client/types.gen";
import { QueryError } from "@/components/common/query-error";
import { EnumToggle } from "@/components/common/enum-toggle";
import { HintedActionIcon } from "@/components/common/hinted-action-icon";
import { ListPagination } from "@/components/common/list-pagination";
import { useIdSelection } from "@/hooks/use-id-selection";
import { confirm } from "@/lib/confirm";

/** 每页条数: 规则表可能有几千条 (r18dev 导入的对照词典), 只在服务端分页取, 不一次渲染. */
const PAGE_SIZE = 50;
const SCOPES = ["manual", "r18dev"] as const;

export interface FacetRulesPanelProps {
  kind: FacetKind;
  /** 批量撤销 (来自 useFacetIdentityActions 的 deleteRules); 单行按钮传单元素数组. */
  onDeleteRules: (ruleIds: number[]) => void;
  /** 删除进行中. */
  deleting?: boolean;
  /** 删除成功; 由调用方在删除 mutation 成功后触发, 用于清空勾选. */
  deletedTick?: number;
}

/**
 * 爬取侧分类的用户规则 (别名 / 黑名单) 入口 + 弹窗.
 * 按钮位于列表壳顶栏 (不随表体滚动), 弹窗内展示规则表; 删除只有批量入口, 单行按钮提交单元素数组.
 * user_tag 无规则, 由调用方自行不渲染.
 */
export function FacetRulesPanel({
  kind,
  onDeleteRules,
  deleting = false,
  deletedTick,
}: FacetRulesPanelProps) {
  const { t } = useTranslation(["metadata", "common"]);
  const [opened, setOpened] = useState(false);
  const [scope, setScope] = useLocalEnumPref(`facet.rules.scope.${kind}`, SCOPES, "manual"); // (fork) 刷新后还在
  const [term, setTerm] = useState("");
  const [page, setPage] = useState(1);
  const [debouncedTerm] = useDebouncedValue(term.trim(), 250);
  const rulesQuery = useQuery({
    ...listFacetRulesOptions({
      path: { kind },
      query: {
        origin: scope,
        q: debouncedTerm || undefined,
        offset: (page - 1) * PAGE_SIZE,
        limit: PAGE_SIZE,
      },
    }),
    enabled: opened,
    placeholderData: keepPreviousData,
  });
  const { data: rulesData } = rulesQuery;
  // 按钮上的条数只要人手建的 (导入词典不算「规则」): 弹窗没打开时只取一条拿总数.
  const { data: countData } = useQuery({
    ...listFacetRulesOptions({ path: { kind }, query: { origin: "manual", limit: 1 } }),
    enabled: !opened,
  });
  const rules: FacetRuleResponse[] = rulesData?.items ?? [];
  const counts = rulesData?.counts ?? countData?.counts ?? {};
  const manualCount = counts.manual ?? 0;
  const dictionaryCount = counts.r18dev ?? 0;
  const total = rulesData?.total ?? 0;
  const totalPages = Math.max(1, Math.ceil(total / PAGE_SIZE));
  const ruleIds = rules.map((rule) => rule.id);
  // 选择只作用于当前页; 换页签、搜索、翻页都清空, 避免勾着看不见的行去批量删除.
  const { selected, selectedIds, toggleOne, toggleAll, isAllSelected, clear } = useIdSelection();
  // oxlint-disable-next-line react/exhaustive-effect-dependencies -- 这些变化时才清空勾选
  useEffect(() => clear(), [scope, debouncedTerm, page, clear]);

  // 删除成功才清空勾选; 失败时保留, 用户不必重挑.
  useEffect(() => {
    if (deletedTick !== undefined) clear();
  }, [deletedTick, clear]);

  /** 规则删除不可撤销 (不回填历史影片), 但仍是小操作; 只做一次不带选项的确认. */
  async function handleDelete(ids: number[]) {
    if (ids.length === 0) return;
    const ok = await confirm({
      title: t("common:actions.delete"),
      message:
        ids.length === 1
          ? t("manage.ruleDeleteBody", {
              name: rules.find((rule) => rule.id === ids[0])?.source_name ?? "",
            })
          : t("manage.ruleDeleteBodyBatch", { count: ids.length }),
      confirmLabel: t("common:actions.delete"),
    });
    if (!ok) return;
    // 选中态等刷新后再清: 请求失败时保留勾选, 用户不必重新挑一遍.
    onDeleteRules(ids);
  }

  return (
    <>
      <Button
        variant="default"
        size="sm"
        leftSection={<IconListCheck size={16} />}
        onClick={() => setOpened(true)}
      >
        {t("manage.rulesTitle")}
        {manualCount + dictionaryCount > 0
          ? ` (${manualCount}${dictionaryCount > 0 ? ` + ${dictionaryCount}` : ""})`
          : ""}
      </Button>

      <Modal
        opened={opened}
        onClose={() => {
          clear();
          setOpened(false);
        }}
        title={t("manage.rulesTitle")}
        size="xl"
        centered
      >
        <Stack gap="sm">
          <Text size="sm" c="dimmed">
            {scope === "manual" ? t("manage.rulesHint") : t("manage.rulesDictionaryHint")}
          </Text>
          <Group gap="sm" wrap="wrap">
            <EnumToggle
              options={SCOPES}
              value={scope}
              onChange={(next) => {
                setScope(next);
                setPage(1);
              }}
              getLabel={(opt) =>
                opt === "manual"
                  ? t("manage.rulesScopeManual", { total: manualCount })
                  : t("manage.rulesScopeDictionary", { total: dictionaryCount })
              }
            />
            <TextInput
              size="sm"
              flex={1}
              miw={160}
              value={term}
              onChange={(event) => {
                setTerm(event.currentTarget.value);
                setPage(1);
              }}
              placeholder={t("manage.rulesSearch")}
              leftSection={<IconSearch size={16} />}
            />
          </Group>
          {rulesQuery.isError && (
            <QueryError error={rulesQuery.error} onRetry={() => void rulesQuery.refetch()} />
          )}
          {rulesData === undefined ? (
            rulesQuery.isError ? null : (
              <Loader size="sm" />
            )
          ) : total === 0 ? (
            <Text size="sm" c="dimmed">
              {debouncedTerm ? t("manage.rulesNoMatch") : t("manage.rulesEmpty")}
            </Text>
          ) : (
            <>
              <Group gap="xs">
                <Button
                  size="xs"
                  variant="light"
                  color="red"
                  leftSection={<IconTrash size={14} />}
                  loading={deleting}
                  disabled={selected.size === 0}
                  onClick={() => void handleDelete(selectedIds)}
                >
                  {t("manage.ruleRemoveSelected", { count: selected.size })}
                </Button>
              </Group>
              {/* 四列宽度之和超过 375px 视口下的弹窗内容区; 交由滚动容器承担横向滚动, 避免列被压窄后逐字换行. */}
              <Table.ScrollContainer minWidth={320}>
                <Table highlightOnHover verticalSpacing="xs">
                  <Table.Thead>
                    <Table.Tr>
                      <Table.Th w={36}>
                        <Checkbox
                          checked={isAllSelected(ruleIds)}
                          onChange={() => toggleAll(ruleIds)}
                        />
                      </Table.Th>
                      <Table.Th>{t("manage.ruleSource")}</Table.Th>
                      <Table.Th>{t("manage.ruleAction")}</Table.Th>
                      <Table.Th>{t("manage.ruleTarget")}</Table.Th>
                      <Table.Th ta="right" w={80}>
                        {t("columns.actions")}
                      </Table.Th>
                    </Table.Tr>
                  </Table.Thead>
                  <Table.Tbody>
                    {rules.map((rule) => (
                      <Table.Tr key={rule.id}>
                        <Table.Td>
                          <Checkbox
                            checked={selected.has(rule.id)}
                            onChange={() => toggleOne(rule.id)}
                          />
                        </Table.Td>
                        <Table.Td>{rule.source_name}</Table.Td>
                        <Table.Td>
                          <Badge variant="light" color={rule.action === "block" ? "red" : "blue"}>
                            {rule.action === "block"
                              ? t("manage.ruleBlock")
                              : t("manage.ruleAlias")}
                          </Badge>
                        </Table.Td>
                        <Table.Td>{rule.target_name ?? "—"}</Table.Td>
                        <Table.Td>
                          <Group justify="flex-end">
                            <HintedActionIcon
                              variant="subtle"
                              color="red"
                              disabled={deleting}
                              label={t("manage.ruleRemove")}
                              onClick={() => void handleDelete([rule.id])}
                            >
                              <IconTrash size={16} />
                            </HintedActionIcon>
                          </Group>
                        </Table.Td>
                      </Table.Tr>
                    ))}
                  </Table.Tbody>
                </Table>
              </Table.ScrollContainer>
              <ListPagination totalPages={totalPages} page={page} onChange={setPage} />
            </>
          )}
        </Stack>
      </Modal>
    </>
  );
}
