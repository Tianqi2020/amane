import { createFileRoute } from "@tanstack/react-router";
import { DataUsagePanel } from "@/components/data-usage/data-usage-panel";

export const Route = createFileRoute("/data")({
  component: DataUsagePanel,
});
