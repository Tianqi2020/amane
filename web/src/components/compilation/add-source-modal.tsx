import { TextInput } from "@mantine/core";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { FormModal } from "@/components/common/form-modal";
import { useLinkEdit } from "./compilation-queries";

/** 手动添加一部收录的影片; 不在库里的番号也可以填. */
export function AddSourceModal({
  metadataId,
  opened,
  onClose,
}: {
  metadataId: number;
  opened: boolean;
  onClose: () => void;
}) {
  const { t } = useTranslation(["metadata", "common"]);
  const [number, setNumber] = useState("");
  const { edit, pending } = useLinkEdit(metadataId, () => {
    setNumber("");
    onClose();
  });
  return (
    <FormModal
      opened={opened}
      onClose={onClose}
      size="simple"
      title={t("compilation.add.title")}
      submitLabel={t("compilation.add.submit")}
      onSubmit={() => edit(number.trim(), "keep")}
      submitting={pending}
      submitDisabled={number.trim() === ""}
    >
      <TextInput
        data-autofocus
        label={t("compilation.add.number")}
        description={t("compilation.add.hint")}
        value={number}
        onChange={(event) => setNumber(event.currentTarget.value)}
      />
    </FormModal>
  );
}
