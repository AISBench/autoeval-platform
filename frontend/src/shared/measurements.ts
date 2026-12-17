export type Measurement = {
  dataset?: string | null;
  dataset_key?: string | null;
  repeat_index?: number | null;
  repeat_count?: number;
};

export function measurementLabel(row: Measurement) {
  const name = row.dataset ?? row.dataset_key ?? "";
  return (row.repeat_count ?? 1) > 1 ? `${name} · 第 ${row.repeat_index} 次` : name;
}

export function datasetSummary(names: string[]) {
  const counts = new Map<string, number>();
  for (const name of names) counts.set(name, (counts.get(name) ?? 0) + 1);
  return Array.from(counts, ([name, count]) => count > 1 ? name + " × " + count : name).join("、");
}
