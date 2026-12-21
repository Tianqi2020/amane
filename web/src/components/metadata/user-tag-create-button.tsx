// (fork) 用户标签页的「新建用户标签」: 名字输入收进按钮弹出的小窗, 列表上方不再常驻输入框.
import { Button, TextInput } from "@mantine/core";
import { notifications } from "@mantine/notifications";
import { IconPlus } from "@tabler/icons-react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { createUserTagsMutation } from "@/client/@tanstack/react-query.gen";
import { FormModal } from "@/components/common/form-modal";
import { extractErrorMessage } from "@/lib/api-error";

export function UserTagCreateButton() {
  const { t } = useTranslation(["metadata", "common"]);
  const queryClient = useQueryClient();
  const [opened, setOpened] = useState(false);
  const [name, setName] = useState("");

  const create = useMutation({
    ...createUserTagsMutation(),
    onSuccess: (res) => {
      // 名称已存在时端点复用原行而不报错, 说「已创建」不成立
      notifications.show({
        message:
          res.created > 0 ? t("common:toast.userTagCreated") : t("common:toast.userTagExists"),
        color: "teal",
      });
      setOpened(false);
      // 前缀失效覆盖用户标签列表的任意筛选组合.
      void queryClient.invalidateQueries({ queryKey: [{ _id: "listFacets" }] });
    },
    onError: (err) =>
      notifications.show({
        message: extractErrorMessage(err, t("common:toast.operationFailed")),
        color: "red",
      }),
  });

  return (
    <>
      <Button
        variant="default"
        leftSection={<IconPlus size={16} />}
        onClick={() => setOpened(true)}
      >
        {t("userTagCreate.open")}
      </Button>
      <FormModal
        opened={opened}
        onClose={() => setOpened(false)}
        onExitTransitionEnd={() => setName("")}
        title={t("userTagCreate.open")}
        size="simple"
        submitLabel={t("common:actions.add")}
        submitting={create.isPending}
        submitDisabled={!name.trim()}
        onSubmit={() => create.mutate({ body: { names: [name.trim()] } })}
      >
        <TextInput
          value={name}
          onChange={(e) => setName(e.currentTarget.value)}
          placeholder={t("detail.newUserTagPlaceholder")}
          data-autofocus
        />
      </FormModal>
    </>
  );
}
