/** (fork) 备份「至少需要」的 GB 数: 向上取到 0.1, 免得显示得和上限一样大却说超了. */
export function needGigabytes(bytes: number): string {
  return (Math.ceil((bytes / 1024 ** 3) * 10) / 10).toFixed(1);
}
